# %% [markdown]
# # 02 - Cost levers on the governed serving paths
#
# **Runs in:** SMUS JupyterLab (or locally, `DEMO_MODE=local`)
# **Talk beats:** §4 (serving paths and cost levers), demo Beat 4 (cost levers in action)
#
# The savings do not multiply automatically. They **compound operationally** because
# the data is governed: governed prompts make caching measurable, versioned inputs make
# batch reliable, and the governed eval set makes distillation safe. Each lever attaches
# where it fits:
#
# | Workload | Serving | Lever | Why it is safe here |
# |---|---|---|---|
# | chat | real-time | prompt caching | stable governed system prefix, reused every call |
# | triage | batch | batch inference | latency-tolerant, versioned inputs |
# | refund | agent | distillation | high-volume look-alike decisions, eval-gated student |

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

from reinvent_demo import config, scenario, source  # noqa: E402

# %% [markdown]
# ## Rebuild the governed, promoted product and measure per-workload usage
#
# Deterministic, so this reconstructs exactly the world notebook 01 promoted.

# %%
v1 = source.generate(config.DATA_VERSION_BEFORE)
v2 = source.generate(config.DATA_VERSION_AFTER)
dp = scenario.build_governed_product(v1)
scenario.run_eval_gate(dp, v2)
usage = scenario.compute_governed_usage(dp, v2)  # promotes + scores, returns per-call usage

# %% [markdown]
# ## Apply the levers and project daily cost at 10,000 interactions/day
#
# Baseline is on-demand real-time for every workload. The lever column applies caching
# to chat, batch to triage, and distillation to refund.

# %%
levers = scenario.record_cost_levers(usage)

print(f"{'workload':8s} {'lever':8s} {'calls/day':>10s} {'$ on-demand':>12s} {'$ with lever':>13s}")
print("-" * 56)
base_by = {r["workload"]: r for r in levers["baseline_rows"]}
for r in levers["lever_rows"]:
    b = base_by[r["workload"]]
    print(f"{r['workload']:8s} {r['lever']:8s} {r['calls_per_day']:>10,d} "
          f"{b['cost_per_day']:>11.2f} {r['cost_per_day']:>13.2f}   {r['why']}")

print("-" * 56)
print(f"{'TOTAL':8s} {'':8s} {'':>10s} {levers['baseline_cost']:>11.2f} {levers['lever_cost']:>13.2f}")
print(f"\nsavings: {levers['savings_pct']:.0f}%  "
      f"(${levers['baseline_cost']:,.2f} -> ${levers['lever_cost']:,.2f} per day)")

# %% [markdown]
# ### The loop closes because there is one source
#
# Batch triage outputs return to the governed product as fresh signals for later
# interactions. That only works because every consumer reads -- and writes back to --
# the same versioned source. Notebook 03 renders the full before/after scoreboard.
