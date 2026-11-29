# %% [markdown]
# # 01 - The governed data product: one source, three consumers
#
# **Runs in:** SMUS JupyterLab (or locally, `DEMO_MODE=local`)
# **Talk beats:** §2 (the governed data product), §3 (one source, three consumers),
# demo Beats 2-3 (governed update + evaluation catches the drift)
#
# Notebook 00 left three private copies and quiet drift. Here we collapse them into one
# **governed data product**: a single versioned source with an accountable contract
# (owner, consumers, freshness, versioning, and a governed evaluation set). All three
# apps subscribe to it. A change to the source is no longer a fact that silently
# propagates -- it is a *proposed version* that must clear an evaluation gate first.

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

from reinvent_demo import config, governed, scenario, source  # noqa: E402

# %% [markdown]
# ## Publish the product on v1 and subscribe all three consumers
#
# One `subscribe_all()` is the whole "one source, many consumers" argument: chat,
# triage and refund all read the same governed version.

# %%
v1 = source.generate(config.DATA_VERSION_BEFORE)
v2 = source.generate(config.DATA_VERSION_AFTER)

dp = scenario.build_governed_product(v1)
print(f"data product: {dp.name!r}  version={dp.version}")
print("subscribers : chat (RAG), triage (fine-tune), refund (tool use)")
print("\nAll three now read ONE source. No private copies, no independent cadences.")

# %% [markdown]
# ## Beat 2: the governed update
#
# Marketing rewrites 500 descriptions. The owner proposes **v2**. Instead of each
# pipeline noticing (or not) on its own schedule, the proposal triggers ONE evaluation
# job against the governed eval set.

# %%
print(f"marketing rewrote {len(v2.rewritten_ids)} descriptions -> owner proposes {v2.version}\n")
gate = scenario.run_eval_gate(dp, v2)

print("evaluation gate results:")
for r in gate.results:
    mark = "PASS" if r.passed else "FLAG"
    print(f"  [{mark}] {r.consumer:7s} {r.metric:18s} {r.score:.2%}   {r.detail}")

print()
if gate.clean:
    print("gate clean -- safe to promote")
else:
    print(f"gate FLAGGED {gate.flagged}: promoting now would ship a regression.")
    print("This is the drift caught BEFORE rollout, not after a customer finds it.")

# %% [markdown]
# ## Beat 3: no silent degradation
#
# The gate flagged the triage model (trained on v1) and the refund agent (stale tool
# cache). Promotion remediates them -- retrain triage, refresh the refund tool, re-index
# chat -- against the same promoted version, then re-scores. The team could instead
# accept the delta with a documented decision; either way it is a *decision*, not a
# silent slide.

# %%
gov = scenario.record_governed_state(dp, v2, gate)

print(f"promoted to {gov['version']}; every consumer remediated against it\n")
print(f"triage: overall {gov['triage']['queue_accuracy']:.1%}  |  "
      f"on {gov['triage']['affected_n']} rewritten products "
      f"{gov['triage']['affected_queue_accuracy']:.0%}")
print(f"refund: {gov['refund']['accuracy']:.1%} accurate  |  "
      f"{gov['refund']['wrongly_approved']} wrongly approved")
print(f"chat:   {gov['chat']['affected_accuracy']:.0%} on rewritten products")
print(f"cross-app consistency on affected tickets: {gov['consistency']['agreement_rate']:.0%}")

# %% [markdown]
# ### Where we are
#
# The correctness half of the scoreboard is now filled in. Notebook 02 attaches the
# cost levers to the governed serving paths; notebook 03 renders the before/after board.
