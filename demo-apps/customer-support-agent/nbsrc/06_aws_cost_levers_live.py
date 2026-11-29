# %% [markdown]
# ## Step 0 - Install the SageMaker SDK into this kernel
#
# Only the fine-tune lever in Step 4 needs this, and only when `DEMO_LAUNCH_TRAINING` is
# on. It is here rather than inline because the version matters: the fine-tune uses
# `sagemaker.jumpstart.estimator`, and SageMaker SDK v3 removed that module, so this pins
# the v2 line (`>=2.198,<3`). An unpinned `pip install sagemaker` resolves to v3 and the
# lever reports `sagemaker.jumpstart is unavailable` instead of launching.
#
# The cell checks for `sagemaker.jumpstart` rather than just `sagemaker`, so a kernel that
# already has v3 gets corrected instead of skipped. If it installs anything, restart the
# kernel and run from the top.

# %%
import importlib.util


def _jumpstart_ready() -> bool:
    """True when the v2 `sagemaker.jumpstart` the fine-tune imports is present."""
    try:
        return importlib.util.find_spec("sagemaker.jumpstart") is not None
    except (ImportError, ValueError):
        return False


if not _jumpstart_ready():
    print("installing sagemaker v2 (the v3 line has no sagemaker.jumpstart)...")
    %pip install -q 'sagemaker>=2.198,<3'
    print("done. RESTART THE KERNEL now, then run from the top.")
else:
    import importlib.metadata

    print(f"sagemaker {importlib.metadata.version('sagemaker')} available, "
          "with sagemaker.jumpstart")

# %% [markdown]
# # 06 - Lower the serving cost with three levers (live on AWS)
#
# **The scenario.** Notebook 05 showed the governed product makes the three AnyCompany apps
# correct and consistent. Here is the other half of the payoff. Once every app reads one
# governed, versioned source, you can serve them for less. This notebook applies three
# common cost levers to the three workloads and measures what each one saves:
#
# * **prompt caching** for the chat assistant. The stable part of the prompt is cached
#   once and reused, so most calls pay for far fewer input tokens.
# * **batch inference** for ticket triage. Triage can wait, so it runs as an overnight
#   batch job over the versioned inputs instead of one call at a time.
# * **fine-tuning and distillation** for triage and refund. A smaller model is trained on
#   the governed data to handle the repetitive, high-volume decisions.
#
# ---
#
# **Goal:** Measure what the three levers save on the governed workloads, and put the
# before/after cost on the scoreboard.
#
# **What happens:** The notebook measures prompt caching live against Amazon Bedrock. Then
# it prepares the batch and training jobs. It projects the daily serving cost at 10,000
# interactions a day two ways, with no levers and with all three, using cost profiles from
# real calls. Both go on the scoreboard.
#
# **Prerequisites:** Run this in SMUS JupyterLab, in the project, after notebook 04 and
# ideally 05. Amazon Bedrock model access (Nova) has to be enabled. Two safety guards
# default to off (see the term below). Leave them off unless you mean to spend money.
#
# **Expected result:** The cache measurement shows a warm call reading most of its prefix
# from cache. The batch and training steps print a plan and create nothing, because the
# guards are off. The final cost row drops by roughly a third once the levers are applied.
#
# **One term used below: guarded step.** A step that would launch a paid AWS job (batch
# inference, fine-tuning, distillation) only runs if you set an environment variable first
# (`DEMO_RUN_BATCH` or `DEMO_LAUNCH_TRAINING`). With the guard off, it prints exactly what
# it would submit and changes nothing. Safe to run as-is. Prompt caching has no guard
# because it is cheap and it is the clearest lever to show live.

# %%
import json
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
    raise RuntimeError("Could not locate reinvent_demo; set DEMO_PACKAGE_DIR.")
sys.path.insert(0, str(_pkg))
if not _cwd_ok():
    os.chdir(_pkg)

# Per-machine settings from the gitignored demo_local.env, if you made one. Applied
# BEFORE the defaults below (so the file wins over them) and before reinvent_demo.config
# is imported (it reads these once, at import). Copy demo_local.env.example to start.
from reinvent_demo import localenv  # noqa: E402

import reinvent_demo  # noqa: E402

# A kernel caches imported modules, so an edit under reinvent_demo/ does nothing
# until the kernel restarts. This says so instead of letting you read old output.
print(reinvent_demo.freshness_note())
print(localenv.describe(localenv.load(_pkg)))

os.environ.setdefault("DEMO_MODE", "aws")
os.environ.setdefault("AWS_REGION", "us-west-2")
# CREDENTIALS. Empty, because a profile name is per-machine: this was the author's own
# profile, which named nothing on anyone else's machine and printed a banner line about a
# profile the reader had never heard of. Set DEMO_AWS_PROFILE in demo_local.env for a
# LOCAL kernel (a kernel does not inherit a shell AWS_PROFILE export, so it has to be
# told somewhere). Inside SMUS JupyterLab leave it empty: no named profiles exist and the
# kernel already IS the project role, so the ambient credentials are the right ones.
# config.aws_session() ignores a profile that is absent rather than failing, and the
# "aws profile" banner line names the identity actually used.
os.environ.setdefault("DEMO_AWS_PROFILE", "")
# Must MATCH the DEMO_NAMESPACE you ran notebook 04 with, or this notebook resolves the
# shared objects instead of the ones you published. Empty means the shared demo objects.
os.environ.setdefault("DEMO_NAMESPACE", "")

from reinvent_demo import (batch, bedrock, config, costs, demo_feed, evidence,  # noqa: E402
                          source, training)

print(config.banner())
if config.IS_LOCAL:
    raise SystemExit("aws-mode only. Set DEMO_MODE=aws.")
# Names the unset variables now, rather than failing later inside a boto3 call.
config.require_aws_settings()

v2 = source.generate(config.DATA_VERSION_AFTER)
products = {d["product_id"]: {**d, "_version": "v2"} for d in v2.products}
pidx = source.policy_index(v2)

# %% [markdown]
# ## Step 1 - Lever 1: prompt caching (measured live)
#
# Triage sends the same instructions and the same governed policy text with every single
# ticket. Only the ticket changes. Prompt caching bills that repeated prefix at a fraction
# of the price after the first call, so the next cell measures it on two real Bedrock
# calls: one cold that writes the prefix, one warm that should read it back.
#
# The prefix carries the full governed policy text, not just the catalogue of policy ids.
# That is what triage genuinely needs in order to cite a section, and it is also what
# makes the prefix long enough to cache at all. Every model sets a minimum prefix length
# for a cache checkpoint (1,024 tokens on Nova, 512 on the Claude line). Below it, the
# call still succeeds and still reports a cache write, but nothing can ever read it, which
# looks exactly like caching being broken. The cell checks the threshold first and tells
# you which situation you are in rather than printing a bare 0%.

# %%
stable_prefix = (bedrock.TRIAGE_SYSTEM
                 + "\n\nPOLICY INDEX (stable, governed)\n" + pidx
                 + "\n\nPOLICIES (full governed text)\n"
                 + "\n\n".join(source._policy_text(p) for p in v2.policies))
sample_ticket = "TICKET\nplease refund the Trail Runner, order #A-1234, unused.\nTRIAGE JSON:"

cache = bedrock.measure_prefix_cache(stable_prefix, sample_ticket)
print(f"model            : {config.AWS.bedrock_model_id}")
print(f"stable prefix    : ~{cache['approx_tokens']} tokens "
      f"(minimum to cache: {cache['min_tokens']})")

if not cache["eligible"]:
    print(f"\nNOT CACHEABLE    : {cache['reason']}")
    print("No hit ratio is recorded, because nothing was measured.")
else:
    cold, warm = cache["cold"], cache["warm"]
    print(f"cold call        : cacheWrite={cold.cache_write_tokens}  "
          f"cacheRead={cold.cache_read_tokens}")
    print(f"warm call        : cacheWrite={warm.cache_write_tokens}  "
          f"cacheRead={warm.cache_read_tokens}")
    print(f"\nserved from cache on the warm call: {cache['cached_tokens']} tokens "
          f"({cache['hit_ratio']:.0%} of input)")
    print(f"reason           : {cache['reason']}")
    if cache["cached_tokens"]:
        evidence.metric("cache_hit_ratio", "Prompt cache hit ratio (chat/triage prefix)",
                        evidence.GOVERNED, min(cache["hit_ratio"], 0.99) * 100, unit="%",
                        detail=f"{cache['cached_tokens']} cached tokens/call, measured")
    else:
        print("No hit ratio is recorded: a write with no read is not a measured hit rate.")

# Handles the later cost levers reuse. Defined for BOTH outcomes so the batch and
# distillation projections below work whether or not the prefix turned out cacheable.
# measured_hit_ratio is 0.0 unless a warm call actually read from cache: an unmeasured
# lever must not be projected as if it had been measured.
measured_hit_ratio = cache["hit_ratio"] if cache["cached_tokens"] else 0.0
_cold = cache["cold"]

# %% [markdown]
# ## Step 2 - Lever 2: batch inference for triage
#
# Triage does not need an instant answer. So it can run as an overnight Bedrock batch job
# over the versioned inputs instead of one call at a time. The next cell builds the batch
# manifest and prints the projected on-demand-versus-batch cost. Then it either submits the
# job or prints the plan, depending on the `DEMO_RUN_BATCH` guard. With the guard off, the
# default, nothing is submitted.

# %%
records = batch.build_manifest(v2, products)
per_call_triage = costs.Usage(system_tokens=cache["approx_tokens"],
                              context_tokens=(_cold.input_tokens if _cold else 0) or 200,
                              input_tokens=0,
                              output_tokens=(_cold.output_tokens if _cold else 0) or 20)
proj = batch.cost_projection(records, per_call_triage)
print(f"triage batch: {proj['records']} records  "
      f"on-demand ${proj['ondemand_cost']} -> batch ${proj['batch_cost']}  "
      f"({proj['savings_pct']:.0f}% saved)")

sub = batch.submit(records)
print("\nbatch job:", json.dumps({k: sub.get(k) for k in
      ("job_name", "records", "submitted", "reason_not_submitted", "job_arn")}, indent=2))

# Hand this run's job to Step 3, so the two steps report the SAME job. Without this, Step 2
# submits a new job whose ARN lives only in `sub` and dies with the cell, while Step 3
# reattaches to whatever DEMO_BATCH_JOB_ARN was pinned to -- two different jobs in one run,
# with the older one on screen. Only a real submission hands off: a guard-off plan created
# nothing, so it must not overwrite a deliberately pinned ARN.
BATCH_ARN_FROM_THIS_RUN = ""
if sub.get("submitted") and sub.get("job_arn"):
    pinned = os.environ.get("DEMO_BATCH_JOB_ARN", "")
    BATCH_ARN_FROM_THIS_RUN = sub["job_arn"]
    os.environ["DEMO_BATCH_JOB_ARN"] = BATCH_ARN_FROM_THIS_RUN
    print(f"\nStep 3 will reattach to this job: {BATCH_ARN_FROM_THIS_RUN}")
    if pinned and pinned != BATCH_ARN_FROM_THIS_RUN:
        print(f"  (overrides the pinned DEMO_BATCH_JOB_ARN for this session only: {pinned})")

# If you enabled the guard, poll + score:
if sub.get("submitted") and sub.get("job_arn"):
    print("polling batch job (may take a while)...")
    status = batch.poll(sub["job_arn"])
    print("status:", status.get("status"))
    if status.get("status") in ("Completed", "PartiallyCompleted"):
        scored = batch.score_output(sub["output_uri"], v2)
        print(f"scored {scored['records']} records from the batch output:")
        print(f"  queue accuracy          : {scored['queue_accuracy']:.1%}")
        print(f"  on rewritten products   : {scored['affected_queue_accuracy']:.1%} "
              f"({scored['affected_n']} tickets)")
        # How each answer was read. An answer that could not be read is a MISS, never a
        # gold-derived value, so a low accuracy with a low read rate means a parsing
        # problem rather than a worse model. Printing both keeps that distinguishable.
        prov = scored["provenance"]
        print(f"  read from model output  : {scored['read_from_model']:.1%} "
              f"(strict {prov['strict']}, lenient {prov['lenient']}, "
              f"unparsed {prov['unparsed']})")

# %% [markdown]
# ## Step 3 - Optional: show a real completed batch job
#
# This cell reattaches to a finished job by ARN and prints its status, model, output
# location, and graded queue accuracy. No resubmit, no waiting.
#
# It takes the ARN from one of two places, and says which, because they can disagree:
# the job Step 2 just submitted (handed over above), or a `DEMO_BATCH_JOB_ARN` you pinned
# to a job you ran earlier. Pinning one and setting `DEMO_RUN_BATCH=0` is the cheap way to
# show a genuine graded result in the room: no new job, no polling wait.
#
# If neither is set, the cell says so and does nothing.

# %%
prior = os.environ.get("DEMO_BATCH_JOB_ARN", "")
if prior:
    # Naming the source matters: a reattach to a pinned job while Step 2 submitted a
    # different one is easy to misread as a result for the job you just watched run.
    if prior == globals().get("BATCH_ARN_FROM_THIS_RUN", ""):
        print("reattaching to the job Step 2 submitted in THIS run")
    else:
        print("reattaching to a PINNED earlier job (DEMO_BATCH_JOB_ARN); "
              "Step 2 did not submit one this run")
    summary = batch.reattach(prior, v2)
    print(json.dumps(summary, indent=2, default=str))
    # Take the triage token profile from the job that actually ran. Step 5 otherwise has to
    # assume one, and the assumption it used was the prompt-cache lever's stable prefix:
    # a much larger prompt than the batch manifest sends, which overstated triage input
    # tokens by about 8x.
    triage_measured = batch.measured_usage(summary.get("scored") or {})
    if triage_measured is not None:
        u = summary["scored"]["usage"]
        print(f"\nmeasured triage token profile from this job "
              f"({u['records_with_usage']:,} records):")
        print(f"  mean input  : {u['mean_input_tokens']}")
        print(f"  mean output : {u['mean_output_tokens']}")
        print("Step 5 will project the triage row from these, not from an assumed prompt.")
else:
    triage_measured = None
    print("(set DEMO_BATCH_JOB_ARN to a completed job to show a real graded batch result)")

# %% [markdown]
# ## Step 4 - Lever 3: fine-tuning and distillation
#
# The last lever trains a smaller, cheaper model on the governed data to handle the
# repetitive, high-volume decisions. The training data is the governed join of transcripts,
# features, and targets. The next cell prepares a fine-tune job and a distillation job.
# Both sit behind the `DEMO_LAUNCH_TRAINING` guard. With it off, you see the dataset sizes
# and the exact job that would run, and nothing launches.

# %%
ft = training.launch_finetune(v2)
print("fine-tune:", json.dumps({k: ft.get(k) for k in
      ("lever", "base_model", "instance_type", "launched", "reason_not_launched", "job_name")}, indent=2))
print("dataset:", ft["dataset"]["train_rows"], "train /", ft["dataset"]["val_rows"], "val")

dist = training.launch_distillation(v2)
print("\ndistillation:", json.dumps({k: dist.get(k) for k in
      ("lever", "teacher_model", "student_model", "prompt_records", "launched",
       "reason_not_launched", "job_arn")}, indent=2))

# %% [markdown]
# ## Step 5 - Record the before/after cost
#
# Now put a number on it. The next cell projects the daily serving cost at 10,000
# interactions a day two ways. No levers, then all three applied: caching on chat, batch on
# triage, distillation on refund. It uses the per-call token profiles measured above.
# Expect the daily cost to drop by about a third. Both numbers go on the scoreboard.

# %%
# one representative call per workload (real usage)
policy_text = source._policy_text(v2.policies[0])
t = next(x for x in v2.tickets if x["intent"] == "return_intent")
_, chat_u = bedrock.chat_answer(products[t["product_id"]], policy_text)
_, refund_u = bedrock.refund_decide(t, products[t["product_id"]], policy_text)

# Triage: prefer the profile measured from the completed batch job (Step 3). Falling back
# to the assumed one is reported, not silent -- the two differ by about 8x, so which one
# produced the number on the scoreboard is not a detail.
triage_u = triage_measured if triage_measured is not None else per_call_triage
triage_source = ("measured from the batch job output" if triage_measured is not None
                 else "ASSUMED from the cache-lever prefix (no completed job to measure)")
print(f"triage token profile: {triage_source}")
print(f"  input {triage_u.total_input():,} / output {triage_u.output_tokens} per call")

per = {"chat": chat_u, "triage": triage_u, "refund": refund_u}

# Distillation: measure the STUDENT on the same request instead of scaling the teacher's
# tokens. A smaller model is not only cheaper per token, it answers at a different length,
# so the teacher's token count is the wrong input for the student's row. This is one extra
# Bedrock call on the cheapest Nova model. A failure (student not enabled in this account)
# falls back to the teacher's profile and says so, rather than silently reporting a
# modelled number as a measured one.
try:
    _, refund_student_u = bedrock.refund_decide(
        t, products[t["product_id"]], policy_text, model_id=config.AWS.distill_model_id)
    student_source = f"measured on {config.AWS.distill_model_id}"
except Exception as exc:  # noqa: BLE001  reason reported, never swallowed
    refund_student_u = refund_u
    student_source = (f"ASSUMED from the teacher's profile ({type(exc).__name__}: "
                      f"{str(exc)[:80]})")
print(f"refund student profile: {student_source}")
print(f"  teacher input {refund_u.total_input():,} / output {refund_u.output_tokens}")
print(f"  student input {refund_student_u.total_input():,} / "
      f"output {refund_student_u.output_tokens}")

# The lever pass differs from the baseline only where the lever CHANGES the tokens sent.
# Caching and batch bill the same tokens differently; distillation swaps the model, so the
# refund row uses the student's measured profile.
per_lever = {"chat": chat_u, "triage": triage_u, "refund": refund_student_u}

base = sum(costs.project_daily(w, per[w], lever="none").cost_per_day for w in per)
lever_map = {"chat": "cache", "triage": "batch", "refund": "distill"}
governed = 0.0
billed_tokens = 0
for w, lv in lever_map.items():
    dp = costs.project_daily(w, per_lever[w], lever=lv,
                             cache_hit_ratio=measured_hit_ratio if lv == "cache" else 0.0)
    governed += dp.cost_per_day
    billed_tokens += dp.as_row()["tokens_per_day"]

evidence.metric("daily_cost", "Serving cost per day", evidence.CURRENT, base, unit="$",
                lower_is_better=True, detail="on-demand, no levers")
# Say which half of this is measurement and which is pricing. A run reports TOKENS; it
# never reports cost, so the batch and distillation discounts are published price ratios
# (COST.batch_multiplier / COST.distilled_cost_ratio) applied to measured token profiles.
# Labelling the whole thing "live-measured" overclaimed the two levers that are not.
_cost_detail = (
    f"tokens measured per workload (triage "
    f"{'from the batch job' if triage_measured is not None else 'assumed'}, "
    f"refund student {'measured' if refund_student_u is not refund_u else 'assumed'}); "
    f"cache hit {measured_hit_ratio:.0%} measured; batch x{config.COST.batch_multiplier:g} "
    f"and distillation x{config.COST.distilled_cost_ratio:g} are published price ratios"
)
evidence.metric("daily_cost", "Serving cost per day", evidence.GOVERNED, governed, unit="$",
                lower_is_better=True, detail=_cost_detail)
raw_tokens = sum(costs.project_daily(w, per[w], lever="none").as_row()["raw_tokens_per_day"]
                 for w in per)
evidence.metric("daily_tokens", "Token volume per day", evidence.CURRENT, raw_tokens,
                unit="tokens", lower_is_better=True)
evidence.metric("daily_tokens", "Token volume per day", evidence.GOVERNED, billed_tokens,
                unit="tokens", lower_is_better=True)

print(f"\nserving cost/day: on-demand ${base:,.2f} -> with levers ${governed:,.2f} "
      f"({(base-governed)/base*100:.0f}% saved)")

# %% [markdown]
# ## Step 6 - Print the final scoreboard
#
# The next cell prints the full scoreboard, now with the cost-lever rows added, and writes
# it to `.demo_state/scoreboard.md`. This is the whole current-versus-governed picture.
# Correctness and consistency from notebook 05, and the cost drop from the levers here.

# %%
evidence.print_console_scoreboard()
out = config.STATE_DIR / "scoreboard.md"
out.write_text(evidence.render_scoreboard("AnyCompany (AWS): your data is your AI advantage"))
print(f"\nwrote {out}")

# %% [markdown]
# ## Step 7 - Export the feed for the demo UI
#
# One more artefact, for a screen rather than a reader.
#
# `demo_feed.json` holds the scoreboard rows (each with its raw value and the string
# printed above) together with the moments the apps captured while running: the knowledge
# base answer and the source it cited, the triage route and the product snapshot it was
# routed from, the refund tool call, and the orchestrator's routing decision. This cell
# only collects and writes. Nothing here recalculates a figure.
#
# Check two things in the output. The moment counts should be non-zero, since notebook 05
# captured them against the real backends. And `triage divergence` should report at least
# one ticket routed from two different snapshot classes, which is the same product giving
# two different answers.
#
# If a count reads zero, the app path behind it fell back to Converse rather than using its
# real backend. Notebook 05 prints the reason when that happens.
#
# To view the feed as a screen rather than as JSON, build the console from a terminal:
# `python3 -m reinvent_demo.demo_console --open`. It writes one self-contained HTML file
# that opens with no server and no network, with a scene per demo beat. Rebuild it after
# re-running any notebook, or it shows the older run.

# %%
feed = demo_feed.build()
feed_path = demo_feed.export()
print(f"wrote {feed_path}\n")
print(demo_feed.summary(feed))
for err in feed["read_errors"]:
    print(f"  unreadable: {err['file']}: {err['reason']}")
