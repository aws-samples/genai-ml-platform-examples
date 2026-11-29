# %% [markdown]
# # 00 - The current state: three apps, three copies, quiet drift
#
# **Runs in:** SMUS JupyterLab (or locally in Kiro, `DEMO_MODE=local`)
# **Talk beats:** Opening (0-9 min) and demo Beat 1 (the problem)
#
# AnyCompany runs three GenAI applications over the same support data:
#
# | App | Pattern | Serving |
# |---|---|---|
# | Customer chat assistant | RAG | real-time inference |
# | Ticket triage model | fine-tune | batch inference |
# | Refund agent | tool use | agent (AgentCore) |
#
# Three teams built them independently, each with its own pipeline over the same
# product catalog, support tickets, and return policies. This notebook makes the
# fragmentation concrete, triggers the marketing rewrite that breaks it, and records
# the **baseline** the closing scoreboard is measured against.
#
# The hinge: a product's **return class** (standard_30d / final_sale / hazmat_no_ship /
# warranty_only) lives inside its description. Correct routing and refund decisions
# depend on it. When marketing rewrites 500 descriptions, the correct answer for those
# products changes -- and only the app reading the *live* data tracks it.

# %%
# --- locate the reinvent_demo package (works in JupyterLab and locally) ----------
import os
import pathlib
import sys


def _find_package_dir():
    seen = set()
    cands = []
    for v in (os.environ.get("DEMO_PACKAGE_DIR"), os.getcwd() if _cwd_ok() else None,
              os.environ.get("PWD"), os.environ.get("HOME"),
              "/home/sagemaker-user", "/root"):
        if not v:
            continue
        p = pathlib.Path(v).expanduser()
        if str(p) in seen:
            continue
        seen.add(str(p))
        cands.append(p)
    for cand in cands:
        for d in [cand, *cand.parents]:
            if (d / "reinvent_demo" / "config.py").is_file():
                return d
    for root in cands:
        for depth in range(1, 4):
            for hit in root.glob("/".join(["*"] * depth) + "/reinvent_demo/config.py"):
                return hit.parent.parent
    return None


def _cwd_ok():
    try:
        os.getcwd()
        return True
    except OSError:
        return False


_pkg = _find_package_dir()
if _pkg is None:
    raise RuntimeError(
        "Could not locate the reinvent_demo package. Upload the demo/ folder and run "
        "from inside it, or set os.environ['DEMO_PACKAGE_DIR'] = '/path/to/demo'."
    )
sys.path.insert(0, str(_pkg))
if not _cwd_ok():
    os.chdir(_pkg)
print(f"reinvent_demo package: {_pkg}")

from reinvent_demo import config, demo_capture, evidence, scenario, source  # noqa: E402

print(config.banner())

# %% [markdown]
# ## Build the single source of truth, then fork it into three private copies
#
# `v1` is what all three apps were built on. `v2` is after marketing rewrites 500
# descriptions. In the fragmented world each app sits behind its own pipeline, so they
# land on different versions:
#
# - **chat** re-indexes often -> already on **v2**
# - **triage** retrains on a schedule -> still on **v1**
# - **refund** tool cache refreshes slowly -> still on **v1**

# %%
evidence.reset()
v1 = source.generate(config.DATA_VERSION_BEFORE)
v2 = source.generate(config.DATA_VERSION_AFTER)

affected = source.affected_tickets(v2)
print(f"marketing rewrote {len(v2.rewritten_ids)} product descriptions")
print(f"-> {len(affected)} in-flight return tickets now have a DIFFERENT correct answer")

manifests = scenario.materialise(v1, v2)
print("\nthree private copies on disk (note the version + description hash divergence):")
for consumer, mani in manifests["copies"].items():
    print(f"  {consumer:8s} version={mani['version']}  "
          f"descriptions_hash={mani['hashes']['product_descriptions']}")

# %% [markdown]
# ## Beat 1: same product, two different answers
#
# Ask the chat assistant and the refund agent about the *same* rewritten product. Chat
# reads the live (v2) description; the refund agent's tool reads its stale (v1) cache.

# %%
cons = scenario.build_current_consumers(v1, v2)
chat, refund = cons["chat"], cons["refund"]

# Find a product whose rewrite changed the REFUND VERDICT, not just the class.
#
# Picking the first affected ticket was not enough. A rewrite always changes the triage
# route, because the queue is keyed on the class, but the refund verdict is
# `class == standard_30d`, so a change between two non-refundable classes moves the class
# and leaves the verdict alone. That selection landed on a warranty_only to
# hazmat_no_ship product, where both apps answered "not refundable" and this beat
# demonstrated two IDENTICAL answers. 69 of the 500 rewritten products behave that way.
flipped = source.refund_verdict_flipped(v1, v2)
demo_ticket = next(t for t in v2.tickets if t["ticket_id"] in set(flipped))
pid = demo_ticket["product_id"]

chat_ans, _ = chat.answer_return_question(pid)
refund_ans, _ = refund.decide_refund(demo_ticket)

print(f"product {pid}  (ticket {demo_ticket['ticket_id']})\n")
print(f"  CHAT   (RAG, index {chat_ans['source_version']}): "
      f"refund_eligible={chat_ans['refund_eligible']}  -- \"{chat_ans['message']}\"")
print(f"  REFUND (tool, cache {refund_ans['tool_snapshot_version']}): "
      f"approved={refund_ans['refund_approved']}  -- {refund_ans['reason']}")
print("\n  ^ same product, two different answers. Neither model hallucinated;")
print("    the data architecture did.")

# Record the comparison so the demo console can render this beat. The AWS run cannot
# supply it: its current-state pass routes through the Converse fallback, so every route
# it captures comes from the governed pass and no ticket has two snapshots to compare.
# This notebook is where the two versions are read side by side, so this is where the
# artifact belongs.
demo_capture.capture_divergence(
    pid, demo_ticket,
    demo_capture.AppAnswer(
        app="chat", reads="RAG index", source_version=chat_ans["source_version"],
        verdict=chat_ans["refund_eligible"], detail=chat_ans["message"]),
    demo_capture.AppAnswer(
        app="refund", reads="product_lookup tool cache",
        source_version=refund_ans["tool_snapshot_version"],
        verdict=refund_ans["refund_approved"], detail=refund_ans["reason"]),
)

# %% [markdown]
# ## Record the baseline
#
# Run all three apps against current reality (v2) and score them. This writes the
# evidence records the Beat-5 scoreboard is built from. Watch the affected slice: the
# triage model's *overall* accuracy still looks fine, which is exactly why the drift
# stays quiet.

# %%
results = scenario.record_current_state(v1, v2)

print("\n--- current-state baseline ---")
print(f"triage: overall queue {results['triage']['queue_accuracy']*100:.1f}%  |  "
      f"on {results['triage']['affected_n']} rewritten products "
      f"{results['triage']['affected_queue_accuracy']*100:.0f}%")
print(f"refund: {results['refund']['accuracy']*100:.1f}% accurate  |  "
      f"{results['refund']['wrongly_approved']} refunds wrongly approved")
print(f"chat:   {results['chat']['affected_accuracy']*100:.0f}% on rewritten products")
print(f"cross-app consistency on affected tickets: "
      f"{results['consistency']['agreement_rate']*100:.0f}%")
print(f"\nprojected serving cost (no levers): ${results['daily_cost']:,.2f}/day  "
      f"({results['daily_tokens']:,} tokens/day)")

# %% [markdown]
# ## The scoreboard so far (current column only)
#
# The governed column is filled in by notebook 03 after the fix.

# %%
evidence.print_console_scoreboard()

out = config.STATE_DIR / "scoreboard.md"
out.write_text(evidence.render_scoreboard("AnyCompany: your data is your AI advantage"))
print(f"\nwrote {out}")

# %% [markdown]
# ### What broke, in one line
#
# Cost and quality did not break *inside* a model. They broke in the **seam** between
# data and serving: three copies, three refresh cadences, no shared version, and no
# evaluation gate to catch the drift before a customer did. Notebook 01 collapses the
# three copies into one governed data product.
