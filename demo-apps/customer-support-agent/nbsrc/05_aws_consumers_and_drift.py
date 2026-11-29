# %% [markdown]
# ## Step 0 - Install the SageMaker SDK into this kernel
#
# The triage app deploys a Qwen model through SageMaker JumpStart, which needs the
# `sagemaker` SDK. It is deliberately not a base dependency of this repo (it is heavy and
# only the triage deploy path uses it), so install it into the running kernel here. Inside
# SMUS JupyterLab this installs into the notebook kernel.
#
# The version matters. SageMaker SDK v3 removed the `sagemaker.jumpstart` module that the
# triage deploy uses, so this cell pins the v2 line (`>=2.198,<3`). An unpinned
# `pip install sagemaker` resolves to v3 and the triage preflight check then reports
# `No module named 'sagemaker.jumpstart'`.
#
# The cell is cheap on re-runs and checks for the `sagemaker.jumpstart` module rather than
# just `sagemaker`, so a kernel that already has v3 gets corrected instead of skipped.
#
# After this cell installs anything, restart the kernel and run from the top. A kernel that
# already imported v3 keeps it in memory until you do.

# %%
import importlib.util


def _jumpstart_ready() -> bool:
    """True when the v2 `sagemaker.jumpstart` the triage deploy imports is present."""
    try:
        return importlib.util.find_spec("sagemaker.jumpstart") is not None
    except (ImportError, ValueError):
        # find_spec raises rather than returning None when `sagemaker` itself is absent
        # or is a namespace package with no loader.
        return False


if not _jumpstart_ready():
    print("installing sagemaker v2 (the v3 line has no sagemaker.jumpstart)...")
    %pip install -q 'sagemaker>=2.198,<3'
    print("done. RESTART THE KERNEL now, then run from the top: a kernel that already "
          "imported sagemaker keeps the old version in memory.")
else:
    import importlib.metadata

    print(f"sagemaker {importlib.metadata.version('sagemaker')} already available "
          "in this kernel, with sagemaker.jumpstart")

# %% [markdown]
# # 05 - Compare non-governed copies with the governed data product
#
# AnyCompany runs three support applications on top of its product catalog. A customer
# **chat assistant** answers return questions. A ticket **triage model** routes each
# support ticket to the right queue. A **refund agent** decides whether a refund is
# allowed. In this notebook those three apps are genuinely different systems on three
# serving stacks, not one model called three ways:
#
# * **Chat** runs on a **managed knowledge base**: an Amazon Bedrock AgentCore knowledge
#   base that this code creates and ingests from the product descriptions, then queries
#   with the retrieve API. No agent or runtime is deployed, just retrieval.
# * **Triage** runs on a **SageMaker JumpStart endpoint**: a Qwen model deployed on
#   SageMaker AI and invoked as a real-time endpoint.
# * **Refund** runs on **Amazon Bedrock Nova with tool use**: a product lookup tool reads
#   a product's return class straight from the catalog data.
#
# The hinge of the demo is the **return class**. That is the routing-relevant attribute
# stored in each product description (`standard_30d`, `final_sale`, `hazmat_no_ship`, or
# `warranty_only`). It decides the correct triage queue and refund verdict. When marketing
# rewrites a description and the class changes, the correct answer changes with it. An app
# reading a stale copy keeps giving the old answer.
#
# Two data worlds sit under those apps. In the **fragmented** world each app owns a private
# copy at its own freshness, so the copies drift apart. In the **governed** world all three
# read the one v2 product published to the SageMaker Catalog in notebook 04. One source.
# One version.
#
# Creating a knowledge base or an endpoint costs money, so both sit behind cost guards
# (`DEMO_BUILD_KB`, `DEMO_DEPLOY_TRIAGE`). They default ON here, so a plain run creates
# these billable resources; set either to `0` to skip that backend, in which case the
# notebook prints the plan and falls back to Amazon Bedrock Converse instead.
# Any cost or token figure here is illustrative, not live pricing. Teardown for the two
# billable resources lives in notebook 99.
#
# ---
#
# **Goal:** Compare the answers from non-governed private copies with the answers from the
# governed data product, with each app on its real serving stack.
#
# **What happens:** The notebook loads both data worlds and inspects one rewritten product.
# It then runs a read-only preflight that previews whether the real backends can deploy in
# this environment. It sets up each real backend behind its cost guard in its own step, the
# chat knowledge base first, then the triage endpoint, then wires them together and writes
# the teardown receipt, printing each app's plan or reason and the governed read source. It
# runs the three apps over a small ticket sample twice, once on the fragmented copies and
# once on the governed product, and records the results. It then shows the refund decision
# on stale v1 versus governed v2 for one rewritten product, checks provenance, and updates
# the scoreboard.
#
# **Prerequisites:** Run this in SMUS JupyterLab after notebook 04 has published the data
# product and created the private copies. Amazon Bedrock access to Nova must be enabled.
# Creating the knowledge base or the endpoint needs the project role and the SageMaker
# execution role, and only happens when its cost guard is on. `DEMO_AWS_EVAL_SAMPLE`
# controls the sample size and defaults to 40.
#
# **Expected result:** The private copies produce inconsistent or incorrect answers for
# rewritten products. The governed product gives all three apps the same current data, so
# their answers agree. The scoreboard shows the comparison from the live sample, and the
# refund before/after shows the verdict flipping once the app reads the governed class.

# %%
import dataclasses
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
os.environ.setdefault("DEMO_DEPLOY_ORCHESTRATOR", "0")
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
# KNOWLEDGE BASE ROLE. The role Bedrock assumes to read S3 for the chat knowledge base.
# Leave empty inside SMUS: the project role is auto-detected. Set it for a LOCAL run, where
# resolving the project role needs DataZone membership the local session does not have.
# This is NOT the SageMaker execution role: its trust policy must allow
# bedrock.amazonaws.com. See RUNBOOK.md "Knowledge base role".
os.environ.setdefault("DEMO_KB_ROLE_ARN", "")

# `governed` is deliberately NOT imported: this notebook binds that name to a product
# dict in Step 1 (`read_governed_product`), so an import of the module would be dead
# from there on. The one constant needed downstream is `aws_run.EVAL_GATE_THRESHOLD`.
from reinvent_demo import (apps, aws, aws_run, config, demo_capture,  # noqa: E402
                           evidence, orchestrator, source)

print(config.banner())
if config.IS_LOCAL:
    raise SystemExit("aws-mode only. Set DEMO_MODE=aws.")
# Names the unset variables now, rather than failing later inside a boto3 call.
config.require_aws_settings()

# %% [markdown]
# ## Step 1 - Load the data for both worlds
#
# The next cell loads the data two ways. First the **fragmented** world: the three private
# copies from notebook 04, with chat on the fresh v2 and triage and refund on the stale
# v1. Then the **governed** world: the one shared product, read through the project's
# catalog subscription. The printout shows where each read came from. That is the
# subscription, a direct prefix, or a local fallback if a version was not published. The
# tickets and correct answers are generated the same way every run, so they are the fixed
# truth the answers get graded against.

# %%
v1 = source.generate(config.DATA_VERSION_BEFORE)
v2 = source.generate(config.DATA_VERSION_AFTER)

gp = aws.GovernedProductAWS()

# Fragmented current state: three private copies, each at its own freshness.
copies = aws_run.read_private_copies(gp)
p_chat_cur = copies["chat"]["products"]      # v2 (fresh RAG index)
p_triage_cur = copies["triage"]["products"]  # v1 (stale fine-tune)
p_refund_cur = copies["refund"]["products"]  # v1 (stale tool cache)
print("current state -- three private copies (separate S3 prefixes):")
for c in ("chat", "triage", "refund"):
    g = copies[c]
    src = "catalog" if g["source"] == "catalog" else "local fallback"
    print(f"  {c:7s} <- {src} {g['objects']} objs  {g.get('root')}")

# Governed state: the ONE governed product every consumer reads -- via its subscription.
governed = aws_run.read_governed_product(gp)
p_gov = governed["products"]
if governed["source"] == "subscription":
    where = (f"catalog SUBSCRIPTION {governed.get('subscription_id')} "
             f"-> asset {governed.get('asset_id')} @ {governed.get('root')}")
elif governed["source"] == "catalog":
    where = (f"direct prefix read {governed.get('root')} "
             f"(subscription path unavailable: {governed.get('subscription_reason')})")
else:
    where = f"local fallback ({governed.get('reason')})"
print(f"\ngoverned state -- one shared product for ALL consumers <- {where}")

affected = source.affected_tickets(v2)
print(f"\nmarketing rewrote {len(v2.rewritten_ids)} descriptions; "
      f"{len(affected)} return tickets affected")

# %% [markdown]
# ## Step 2 - Inspect the same product in v1 and v2
#
# Before asking a model anything, look at the data it receives. The next cell selects one
# product changed by the marketing rewrite and prints the actual records loaded in Step 1:
#
# * **v1** is the stale private copy used by triage and refund.
# * **v2** is the current governed product read through the catalog subscription.
#
# The records should look almost the same. Focus on `return_class` and `description`.
# Those fields changed, and that is why the correct routing and refund decision changed.
# The matching return ticket is printed too.

# %%
import json

example_ticket = next(ticket for ticket in v2.tickets if ticket["ticket_id"] == affected[0])
example_product_id = example_ticket["product_id"]
product_v1 = p_triage_cur[example_product_id]
product_v2 = p_gov[example_product_id]
product_fields = ("product_id", "name", "category", "season", "return_class", "description")

print(f"product changed by the rewrite: {example_product_id}\n")
for label, product in (("v1: stale private copy", product_v1),
                       ("v2: current governed product", product_v2)):
    record = {field: product[field] for field in product_fields}
    print(f"{label}\n{json.dumps(record, indent=2)}\n")

print(f"matching return ticket {example_ticket['ticket_id']}:\n"
      f"{example_ticket['transcript']}")

# %% [markdown]
# ## Step 3 - Preflight the real backends (read-only)
#
# Before you flip the cost guards on, check what your environment can actually do. This
# step is READ-ONLY. It creates nothing, deploys nothing, and ingests nothing. It only
# does import checks, identity and describe reads, and metadata lookups, then prints a
# go/no-go table for the two billable backends: the managed knowledge base and the
# JumpStart triage endpoint.
#
# Read the STATUS column like this:
#
# * `blocked` is a hard stop for that resource. The guarded setup in Step 4 will fall back
#   to Bedrock Converse instead of creating it until you fix the blocked row.
# * `warn` is advisory. The run can still proceed, but the note is worth reading (a
#   G-instance endpoint quota of zero is the classic one).
# * `ok` means the prerequisite holds. `skipped` means the check does not apply here, for
#   example everything but the mode row when you are in local mode.
#
# Nothing here fails the cell. A blocked row is information, not an error, and the later
# steps already fall back on their own.

# %%
report = apps.preflight(gp)

name_width = max(len(c["name"]) for c in report["checks"])
for c in report["checks"]:
    print(f"{c['name']:<{name_width}}  {c['status'].upper():<8}  {c['message']}")
print(f"\noverall: {report['overall'].upper()}")

# %% [markdown]
# ## Step 4 - Set up the chat knowledge base
#
# First backend. The chat assistant reads the one v2 governed product from a managed
# knowledge base, so this cell builds the v2 product dict from the governed read and calls
# `setup_chat_kb`, gated by `DEMO_BUILD_KB`. On the guard-on path it creates the knowledge
# base, points a managed S3 connector at the governed data notebook 04 published, and
# starts an async ingestion job to index it. Indexing keeps running after the call returns,
# so retrieval sharpens over the next few minutes.
#
# The knowledge base needs a SageMaker execution role. It is resolved for you from the
# project: the SMUS project role (the `datazone_usr_role_...` that SageMaker is allowed to
# assume), derived from the domain and project you set above. That works both inside SMUS
# and from a local notebook. To pin a specific role instead, set `DEMO_SM_EXEC_ROLE` and
# that value wins.
#
# The cell also prints the governed read source once (`subscription`, `catalog`, or
# `local`) and defines the `_describe` helper the next two cells reuse. If the guard is off
# or the backend is unavailable, it prints the plan or the reason and chat falls back to
# Amazon Bedrock Converse.

# %%
# The one governed v2 product dict every app reads (Req 4.1, 4.4): the same dict loaded in
# Step 1 through read_governed_product, not a separate load path.
governed_products_v2 = p_gov

# Print the governed read source once here -- this is the notebook's job, not run_pass's
# (Req 4.3).
print(f"governed read source: {governed['source']}\n")


def _describe(status):
    if status.available:
        return f"REAL backend (handle: {sorted(status.handle)})"
    if status.plan:
        # guard-off plan-only: print what it would have created
        calls = "; ".join(status.plan.get("calls", [])) or "(plan)"
        return f"fallback to Converse -- {status.reason}\n    plan: {calls}"
    return f"fallback to Converse -- {status.reason}"


# Guarded setup. Returns a BackendStatus: available means the managed knowledge base is
# usable; a guard-off or unavailable status carries the plan or the reason to print.
chat_status = apps.setup_chat_kb(governed_products_v2, gp=gp)
print(f"{chat_status.name:7s}: {_describe(chat_status)}")

# Wait until the index can actually answer, not just until ingestion says COMPLETE.
#
# A completed ingestion job does not mean the vector index is queryable. On a first run in
# a fresh namespace the job finished at 05:50:27, this pass started at 05:52:00, and the
# first four retrievals returned 0, 0, 4 and 3 passages with the product record in none of
# them. Chat was scored 50% and the board printed "regressed" beside it. Everything from
# 05:52:12 on returned 16 to 20 and parsed cleanly.
#
# The probe asks the same question the graded path asks, for one known product, and waits
# for that product's governed record to come back. A timeout is reported and the pass still
# runs: chat answers then record as misses, which is the right result for an index that
# cannot answer, and the printed reason says it was readiness rather than accuracy.
kb_ready = apps.wait_for_kb_ready(chat_status, governed_products_v2)
if kb_ready["ready"]:
    print(f"         index ready after {kb_ready['attempts']} probe(s), "
          f"{kb_ready['waited_s']:.0f}s waited ({kb_ready['probe_product']})")
else:
    print(f"         INDEX NOT READY: {kb_ready['reason']}")

# %% [markdown]
# ## Step 4b - Ask the catalog assistant one question and read its source
#
# The catalog assistant answers a return question for one product by retrieving from the
# managed knowledge base, the service-managed index built over the governed v2 data. The
# demo product `P-10004` is one marketing rewrote: its return class became `final_sale` in
# v2. A correct answer here proves ingestion picked up that change.
#
# This step runs only against the real knowledge base. In local rehearsal there is no
# governed S3 location to point at, so the cell says so and skips rather than show a
# placeholder. You will see the answer, then the source URI it was grounded in: a path under
# the governed `source/v2/` prefix, not a private copy.

# %%
CATALOG_DEMO_PRODUCT = "P-10004"  # rewritten to final_sale in v2; its answer proves ingestion

if not (chat_status.available and chat_status.handle.get("knowledge_base_id")):
    print(f"catalog assistant: knowledge base not available ({chat_status.reason}).")
    print("This grounded-source step needs the real managed knowledge base. Run it in")
    print("SMUS with DEMO_BUILD_KB on; local rehearsal has no governed S3 URI to show.")
else:
    answer, _usage = apps.chat_answer_kb(
        CATALOG_DEMO_PRODUCT, "Can I return this item?", chat_status
    )
    # The capture sink wrote the slide artifact as a side effect; read it back to show the
    # governed source URI the retrieve returned (the citation), exactly as the slide points at.
    import json as _json

    art = config.ARTIFACT_DIR / "demo" / f"catalog.{CATALOG_DEMO_PRODUCT}.json"
    captured = _json.loads(art.read_text()) if art.exists() else {}
    citations = captured.get("citations", [])

    print(f"product   : {CATALOG_DEMO_PRODUCT}")
    print(f"question  : Can I return this item?")
    print(f"answer    : return_class = {answer.get('return_class') or '(unread)'}")
    print(f"message   : {answer.get('message','')}")
    print()
    print(f"grounded in {len(citations)} governed source(s):")
    for c in citations:
        uri = c.get("source_uri", "")
        gov = "governed v2" if c.get("is_governed_version") else "NOT governed v2"
        score = c.get("score")
        score_s = f"  score={score:.2f}" if isinstance(score, (int, float)) else ""
        print(f"  - {uri or '(no source uri)'}  [{gov}]{score_s}")
    if captured.get("cited_governed"):
        print()
        print("cited_governed = True: the answer is grounded in the governed v2 location.")
    else:
        print()
        print("cited_governed = False: no governed source URI was returned (check the KB).")
    print()
    print(f"artifact: {art}")

# %% [markdown]
# ## Step 5 - Deploy the triage endpoint
#
# Second backend, on its own cell so a slow or failing deploy does not touch the chat setup
# above. `setup_triage_endpoint` deploys or reuses the Qwen JumpStart endpoint, gated by
# `DEMO_DEPLOY_TRIAGE`. On the guard-on path it deploys a GPU endpoint through SageMaker
# JumpStart, which can take several minutes. If `DEMO_QWEN_ENDPOINT_NAME` is set it reuses
# that endpoint and deploys nothing.
#
# Like the knowledge base, a deploy needs a SageMaker execution role. It uses the same
# project role resolved above (or `DEMO_SM_EXEC_ROLE` if you pinned one). SageMaker assumes
# that role to read the JumpStart model artifact, so the role has to be one SageMaker
# trusts. The cell prints whether triage is on its real endpoint or falling back, plus the
# plan (guard off) or the reason (unavailable).

# %%
triage_status = apps.setup_triage_endpoint()
print(f"{triage_status.name:7s}: {_describe(triage_status)}")

# %% [markdown]
# ## Step 6 - Wire the backends and write the teardown receipt
#
# Last setup step. It bundles whatever came up into a `Backends` object for the run in the
# next step. A backend that is unavailable is passed as `None`, so that workload uses the
# Converse fallback. The refund agent uses Nova tool use with no cost guard, so its v2
# product dict is always wired in and each item still falls back per call during the run if
# Bedrock is unreachable.
#
# When a guard actually created a resource, the cell writes its handles to
# `.demo_state/`, the receipt the teardown cells in notebook 99 read (its filename carries
# your namespace, so a run cannot overwrite another namespace's receipt). A reused
# endpoint or a guard-off plan-only run created nothing, so it writes no receipt and 99
# deletes nothing. Any token or dollar figure from these backends is illustrative, not live
# pricing.

# %%
# Wire the available backends into a Backends bundle for run_pass. A None or unavailable
# field means that workload uses the Converse fallback. Refund tool use needs no guard, so
# refund_products is always the governed dict; the tool-use call falls back per item
# inside run_pass when Bedrock is unreachable (Req 3.4).
backends = aws_run.Backends(
    chat=chat_status if chat_status.available else None,
    triage=triage_status if triage_status.available else None,
    refund_products=governed_products_v2,
)
print(f"refund : Nova tool use over the v2 governed catalog (no cost guard)")

# Teardown receipt: write created handles to the namespaced receipt in .demo_state/ ONLY
# when a guard
# actually created a resource. A reused endpoint (handle["reused"] True) or a guard-off
# plan-only status created nothing, so it contributes no handle. Notebook 99's teardown
# cells read this receipt; a plan-only run leaves an empty apps list so 99 deletes nothing.
#
# A FAILED chat setup is recorded too, keyed off the handle rather than `available`. A
# knowledge base whose data source failed still exists and still has to be deleted, and it
# used to go unrecorded: every attempt left another orphan behind with nothing pointing at
# it. The handle is the record of what was created, which is independent of whether the
# backend ended up usable.
apps_receipt = {"knowledge_base": None, "triage_endpoint": None}
if chat_status.handle.get("knowledge_base_id"):
    apps_receipt["knowledge_base"] = {
        "knowledge_base_id": chat_status.handle.get("knowledge_base_id"),
        "data_source_id": chat_status.handle.get("data_source_id"),
        "ingestion_job_id": chat_status.handle.get("ingestion_job_id"),
        # Why it is being recorded, so 99's dry run reads as a deliberate cleanup of a
        # failed attempt rather than an unexplained deletion.
        "setup_failed_reason": None if chat_status.available else chat_status.reason,
    }
if (triage_status.available and not triage_status.handle.get("reused")
        and triage_status.handle.get("endpoint_name")):
    apps_receipt["triage_endpoint"] = {
        "endpoint_name": triage_status.handle.get("endpoint_name"),
        # The model name is NOT derivable from the endpoint name: JumpStart generates them
        # independently and they differ in the millisecond field, so notebook 99 could not
        # delete the model and left it behind. Recorded here so teardown does not have to
        # go looking for it.
        "model_name": triage_status.handle.get("model_name"),
        "reused": False,
    }

apps_path = config.apps_state_path()
if apps_receipt["knowledge_base"] or apps_receipt["triage_endpoint"]:
    # MERGE, never replace. This cell used to write the dict above over the whole file,
    # which erased entries earlier runs had recorded. An AgentCore runtime recorded by
    # Step 11 was wiped by the next run's Step 6 and left billing with nothing pointing
    # at its id. `update_receipt` only overwrites an entry with a non-empty value, so a
    # run that creates nothing cannot delete another run's record of something live.
    apps_receipt = config.update_receipt(apps_path, apps_receipt)
    print(f"\nwrote {apps_path} (teardown handles for notebook 99)")
    kept = [k for k, v in apps_receipt.items()
            if v and k not in ("knowledge_base", "triage_endpoint")]
    if kept:
        print(f"  kept from earlier runs: {kept}")
else:
    print("\nno resource created (guards off or endpoint reused); "
          "no teardown handles written")

# %% [markdown]
# ## Step 7 - Measure the current state over a sample
#
# Scale it up from one product to a sample. The next cell takes one set of tickets and runs
# all three apps against it in the **current** state, where each app reads its own private
# copy and triage and refund are stale.
#
# The refund agent uses the same tool-use loop here that it uses in the governed state,
# pointed at its own stale cache, so its rows later compare two data versions rather than
# two serving mechanisms. Chat and triage still go through Converse in this pass: there is
# no v1 knowledge base to retrieve from, so their cost rows do mix the two, and the
# scorecard says so on the row.
#
# This pass is also the evaluation set. Step 7b scores these same numbers against the
# version the owner wants to publish, which is what a gate does, so no ticket is sent to a
# model twice.
#
# Watch triage accuracy on the rewritten products and the count of refunds wrongly
# approved. Both should look bad here. That is the point.

# %%
sample = aws_run.pick_sample(v2, aws_run.AWS_EVAL_SAMPLE)
print(f"sample size: {len(sample)} tickets (drift-weighted)\n")

print("running CURRENT state (three private copies)...")
# The refund agent runs its REAL tool-use loop here too, pointed at its own stale cache.
#
# This pass used to take the Converse fallback for all three apps, which meant the refund
# rows compared a single pasted-in lookup against a two-turn tool loop. The cost column
# then measured the serving mechanism, not the data: it read "regressed -574%" on a board
# whose whole claim is that the data is the variable. Beat 1 already describes this agent
# as reading a "product_lookup tool cache", so the tool is what it should be calling; the
# only thing the fragmented world changes is which snapshot that tool reads.
#
# chat and triage still fall back to Converse, and for a reason rather than convenience:
# there is no v1 knowledge base to retrieve from, and the endpoint is a separate decision.
# Their cost rows therefore still mix mechanism with data, which `_cost_detail` states.
cur = aws_run.run_pass(p_triage_cur, v2, sample, phase=evidence.CURRENT,
                       chat_products=p_chat_cur,
                       backends=aws_run.Backends(refund_products=p_refund_cur))
aws_run.record_metrics(cur, evidence.CURRENT)

# current-phase data-architecture rows (fragmented world): 3 copies, drift found late
evidence.metric("source_copy_count", "Duplicated copies of the source", evidence.CURRENT,
                3, unit="copies", lower_is_better=True)
evidence.metric("drift_detection_time", "Time to detect drift", evidence.CURRENT,
                3 * 24 * 60, unit="min", lower_is_better=True,
                detail="by customer escalation (illustrative)")

# %% [markdown]
# ## Step 7b - Run the evaluation gate before promoting
#
# The owner wants to publish the rewritten descriptions. Before anything adopts them, every
# consumer is scored against the new version's correct answers, using the numbers Step 7
# just measured. A consumer below the threshold (95%) is flagged. This is the drift being
# caught before rollout instead of a week later through customer escalations.
#
# Expect triage and refund to be flagged, because they read stale copies, and chat to pass,
# because it reads live. The next cell prints one line per consumer with the metric it was
# judged on.
#
# A flagged gate holds the rollout here. The governed pass in Step 7d reads whatever
# Step 7c hands it, so until someone approves, there is nothing for it to read and it does
# not run. Nothing is simulated: the data each consumer reads is the thing being withheld.

# %%
gate = aws_run.eval_gate(cur)
print(f"proposed version: {gate.proposed_version}   "
      f"threshold: {aws_run.EVAL_GATE_THRESHOLD:.0%}\n")
for r in gate.results:
    print(f"  {'PASS' if r.passed else 'FLAG'}  {r.consumer:7s} "
          f"{r.metric:18s} {r.score*100:5.1f}%   {r.detail}")

# `rem` is what the governed pass reads. Leaving it None is the hold: Step 7d checks for it
# and skips rather than running on a snapshot that was wired up before the gate ran.
rem = None
if gate.clean:
    print("\ngate clean: no consumer regressed below the threshold. The rollout proceeds.")
else:
    print(f"\ngate FLAGGED {gate.flagged}: the rollout is HELD.")
    print("   promoting without remediation would ship this regression to those consumers.")
    print("   run Step 7c to approve and remediate.")

# Beat 3's artifact, recorded at the hold. `approved=False` here is the truth about a run
# that stopped at the gate, and the console renders it as held rather than as broken.
demo_capture.capture_gate(
    gate, threshold=aws_run.EVAL_GATE_THRESHOLD, enforced=not gate.clean,
    held=not gate.clean, approved=False,
    enforcement_note="The gate withheld the governed pass. Each consumer reads the "
                     "snapshot the approval step hands it, so a flagged rollout has "
                     "nothing to read until someone releases it.")

# %% [markdown]
# ## Step 7c - Approve the rollout and remediate what was flagged
#
# This is the human decision the gate exists to force. Approving hands every consumer the
# governed version and records what that changed, per consumer, by comparing the version
# each one was reading before against the one it reads now.
#
# Expect triage and refund to switch from v1 to v2. Chat shows no change, and the reason is
# worth reading out: in the governed pass chat reads the managed knowledge base index, so
# re-indexing it is an ingestion job in notebook 04 rather than a step here. That is a real
# difference between consumers, not a gap in the demo.

# %%
rem = aws_run.remediate(gate, stale=p_triage_cur, governed_products=p_gov)
print(f"approved by {rem.approved_by}\n")
for a in rem.actions:
    mark = "FIXED" if a["remediated"] else "  --  "
    print(f"  {mark}  {a['consumer']:7s} {a['from_version']} -> {a['to_version']}  "
          f"{a['action']}" + (f"   ({a['reason']})" if a["reason"] else ""))
print(f"\nremediated: {rem.remediated or ['none']}")

# Re-record the same gate, now carrying the approval and what it did. The later record is
# the fuller account of one gate run, so it replaces the held one written in Step 7b.
demo_capture.capture_gate(
    gate, threshold=aws_run.EVAL_GATE_THRESHOLD, enforced=not gate.clean,
    held=not gate.clean, approved=True, approved_by=rem.approved_by,
    actions=rem.actions,
    enforcement_note="The gate withheld the governed pass until this approval, which "
                     "then handed each flagged consumer the governed version. The "
                     "actions below are derived from the version tag each consumer read "
                     "before and after, not asserted.")

# %% [markdown]
# ## Step 7d - Run the governed state over the same sample
#
# Now the same tickets, the same apps, one shared product. Every app reads the version the
# approval in Step 7c handed it, through the real backends set up in Step 4, falling back
# per call when a backend is unavailable.
#
# What changed since Step 7, stated precisely, because the scorecard depends on it. For
# **refund**, only the data: the same tool-use loop, now reading the governed snapshot
# instead of its stale cache. For **chat** and **triage**, the data and the serving path
# both changed, because the governed versions of those apps are a managed knowledge base
# and a hosted endpoint, and there is no v1 equivalent of either to compare against. So
# the refund rows isolate the data, and the chat and triage cost rows do not.
#
# If you skipped Step 7c, this cell stops with a message telling you to approve first. It
# stops here deliberately rather than later: a governed pass reading a snapshot that was
# wired up before the gate ran would report a fix the gate did not cause.
#
# Cross-app consistency is the third number worth watching. It asks whether chat and the
# refund agent give the same answer about the same product, with no correct answer
# involved, which is what a customer who asks twice through two channels actually gets.
#
# The cell also records the four data-architecture findings (how many copies exist, whether
# freshness is coordinated, how drift surfaces, whether the apps agree). Those are the
# qualitative rows on the closing scoreboard.

# %%
if rem is None:
    raise RuntimeError(
        "The gate held this rollout and it has not been approved. Run Step 7c, which "
        "hands each consumer the version it should read, then run this cell again. "
        "Stopping here on purpose: a governed pass that read a snapshot wired up before "
        "the gate ran would report a fix the gate did not cause.")

print("running GOVERNED state (one shared product, three real backends)...")
# Every consumer reads the snapshot the approval handed it, not one wired up earlier.
# Available backends route through apps.py (managed KB, JumpStart endpoint, Nova tool
# use); an unavailable backend or a per-call failure falls back to Converse, so the pass
# always completes (Req 5.3 retains this pass).
approved_backends = dataclasses.replace(backends,
                                        refund_products=rem.refund_products)
gov = aws_run.run_pass(rem.products, v2, sample, phase=evidence.GOVERNED,
                       backends=approved_backends)
aws_run.record_metrics(gov, evidence.GOVERNED)

# Cross-app consistency, for both phases, from what the run measured: does chat give the
# same refund answer as the refund agent for the same product? No gold value is involved,
# so this is the one row that reports what a customer asking twice would actually get.
for _phase, _res in ((evidence.CURRENT, cur), (evidence.GOVERNED, gov)):
    _c = _res["consistency"]
    if _c["n"]:
        evidence.metric("answer_consistency", "Cross-app answer consistency (affected)",
                        _phase, _c["agreement_rate"] * 100, unit="%",
                        detail=f"{_c['n']} affected tickets"
                               + (f", {_c['undetermined']} unreadable pair(s) excluded"
                                  if _c["undetermined"] else ""))
    else:
        print(f"  {_phase}: consistency not recorded (no affected return ticket in this "
              f"sample produced a readable answer from both chat and refund)")

# Structural rows. These describe the architecture rather than a model result, so they are
# declared. Both detection times say they are illustrative: nothing here times a gate, and
# the governed row used to read "governed evaluation job", which on a slide looks like a
# duration a job reported.
evidence.metric("drift_detection_time", "Time to detect drift", evidence.GOVERNED,
                8, unit="min", lower_is_better=True,
                detail="one evaluation pass over the sample (illustrative)")
evidence.metric("source_copy_count", "Duplicated copies of the source", evidence.GOVERNED,
                1, unit="copies", lower_is_better=True)

# The four data-architecture findings, derived from the two passes above. The gate from
# Step 7b and the release from Step 7c are handed in rather than recomputed, so the
# findings, the gate artifact and the panel the console renders can never disagree about
# what was flagged or what was fixed. Without these an aws-mode run records numbers and
# none of the qualitative rows that frame them.
aws_run.record_findings(cur, gov, gate, rem)

# Per-call fallbacks are recorded as data on the pass (never swallowed). Print them so an
# unavailable backend that fell back mid-sample is visible, not hidden.
for label, res in (("current", cur), ("governed", gov)):
    fb = res.get("fallbacks")
    if fb:
        for workload, items in sorted(fb.items()):
            print(f"  {label} {workload}: {len(items)} item(s) fell back to Converse "
                  f"(e.g. {items[0]['reason']})")

print("\n=== sampled results (real backends where available) ===")
print(f"triage affected: current {cur['triage']['affected_queue_accuracy']:.0%} "
      f"-> governed {gov['triage']['affected_queue_accuracy']:.0%}")
print(f"refund wrongly approved: current {cur['refund']['wrongly_approved']} "
      f"-> governed {gov['refund']['wrongly_approved']}")
print(f"chat vs refund agree: current {cur['consistency']['agreement_rate']:.0%} "
      f"-> governed {gov['consistency']['agreement_rate']:.0%} "
      f"(on {gov['consistency']['n']} affected tickets)")

# %% [markdown]
# ## Step 8 - See the refund decision flip on one rewritten product
#
# One clear before/after. The next cell picks a product whose return class changed between
# v1 and v2, then runs the refund agent twice for a matching ticket: once reading the stale
# v1 class, once reading the governed v2 class. The v2 side uses Nova tool use over the
# governed catalog when the tool-use loop is reachable, else it falls back to Converse. The
# gold answer is printed alongside, so you can see which side is right. Same product, same
# ticket, two verdicts. The only difference is the class the agent read.

# %%
cmp = aws_run.compare_refund_v1_v2(p_refund_cur, p_gov, v2,
                                   products_v2_for_tool=governed_products_v2)
print(f"product {cmp['product_id']}: return class {cmp['class_v1']} -> {cmp['class_v2']}\n")
print(f"  REFUND reads v1 (stale): approved="
      f"{aws_run.fmt_verdict(cmp['refund_approved_v1'], cmp['refund_how_v1'])}")
print(f"  REFUND reads v2 (governed): approved="
      f"{aws_run.fmt_verdict(cmp['refund_approved_v2'], cmp['refund_how_v2'])}")
print(f"  gold refund_eligible -> {cmp['gold_refund_eligible']}")
if cmp.get("v2_fallback_reason"):
    print(f"  (v2 side fell back to Converse: {cmp['v2_fallback_reason']})")

# %% [markdown]
# ## Step 9 - Check the answers were really read from the model
#
# One honesty check before we trust the numbers. The next cell prints the provenance rate
# from the header, with a per-app breakdown. Expect it to be high. If it were low, the
# accuracy above would be measuring answer parsing, not the data. That would make the
# results meaningless, so this step guards against it.

# %%
for label, res in (("current", cur), ("governed", gov)):
    p = aws_run.provenance_rate(res)
    per = "  ".join(f"{w}={r:.0%}" for w, r in sorted(p["per_workload"].items()))
    flag = "" if p["overall"] >= aws_run.PROVENANCE_THRESHOLD else "   <-- below threshold"
    print(f"{label:9s} {p['overall']:>6.0%} of {p['answers']} answers read from model "
          f"output   ({per}){flag}")

print("\nbreakdown (json / heuristic / undetermined for chat+refund; "
      "strict / lenient / unparsed for triage):")
for label, res in (("current", cur), ("governed", gov)):
    for w, counts in sorted(res["provenance"].items()):
        detail = ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
        print(f"  {label:9s} {w:7s} {detail}")

# %% [markdown]
# ## Step 10 - Update the scoreboard
#
# The next cell prints the current-versus-governed scoreboard from this run and writes it
# to `.demo_state/scoreboard.md`. These rows come from the small live sample. Want tighter
# numbers? Rerun with a larger `DEMO_AWS_EVAL_SAMPLE`. Notebook 06 stacks the cost-lever
# rows on top of these.

# %%
evidence.print_console_scoreboard()
out = config.STATE_DIR / "scoreboard.md"
out.write_text(evidence.render_scoreboard("AnyCompany (AWS): your data is your AI advantage"))
print(f"\nwrote {out}")
print("\nNote: numbers are from a small live sample; rerun with a larger "
      "DEMO_AWS_EVAL_SAMPLE for tighter estimates.")

# %% [markdown]
# ## Step 11 - Route one request through the orchestrator
#
# The three apps so far each run on their own. Slide 18 adds a supervisor on top: it reads
# one incoming request, picks the single app that should handle it, and passes that app's
# answer straight back. This cell builds a `Capabilities` bundle from the exact backends and
# governed v2 data the earlier steps already resolved (no backend is re-created), then routes
# one refund request for the rewritten product from Step 2.
#
# The run honors `DEMO_DEPLOY_ORCHESTRATOR`, set to `0` at the top so local is the default. In
# local mode the supervisor routes by keyword rule and makes no AWS call. You will see the
# route it chose (`refund`), the tool it called, the tool result, and the path of the
# slide-18 artifact that records the decision. Set `DEMO_DEPLOY_ORCHESTRATOR=1` to instead
# deploy and invoke the hosted agent on Amazon Bedrock AgentCore Runtime, in which case the
# cell prints the live runtime arn, session id, and X-Ray trace id.
#
# With the guard on, the hosted path can still fail: a missing execution role, a runtime
# that never reaches `READY`, an AgentCore error. The cell then says it routed locally and
# prints the reason. A common one is `no execution role resolved`, which wants
# `DEMO_SM_EXEC_ROLE` set or the notebook run inside the SMUS project.
#
# If a runtime was created before the failure, the cell says so and records its id. That
# runtime is billable, so notebook 99 needs the id to delete it.

# %%
# Reuse the exact objects earlier steps resolved: the chat and triage BackendStatus, the one
# governed v2 product dict, and the policy text/index + indexed products the triage and refund
# wrappers need. Nothing is re-resolved here.
caps = orchestrator.Capabilities(
    chat_status=chat_status,
    triage_status=triage_status,
    products_v2=governed_products_v2,
    policy_text=source._policy_text(v2.policies[0]),
    policy_index=source.policy_index(v2),
    indexed_products=governed_products_v2,
)

# One representative request: a refund ask about the product Step 2 showed being rewritten.
# The refund keyword routes it to decide_refund, which reads the governed return class.
request = {
    "prompt": f"Can I get a refund for ticket {example_ticket['ticket_id']}?",
    "ticket": example_ticket,
    "product_id": example_product_id,
}

result = orchestrator.route(request, caps)

# Report what ACTUALLY happened, not what the guard asked for. Three outcomes, and they
# need telling apart, because two of them look like success if you only check one field.
#
# `has_runtime` asks whether an AgentCore runtime EXISTS, and it needs the arn, not just a
# non-null handle: a failed deploy returns a handle with every field blank. `hosted` asks
# whether this answer came back THROUGH that runtime, which is what `trace.synthetic`
# records (the local supervisor marks its trace synthetic; a real invoke does not).
#
# The two questions have different answers when a deploy half-succeeded. The runtime was
# created, so it is billable and must be torn down, while the answer came from the local
# supervisor. The reason is printed on every path, so a blank field always has its
# explanation next to it.
has_runtime = result.runtime is not None and bool(result.runtime.agent_runtime_arn)
hosted = has_runtime and not result.trace.synthetic
artifact = config.ARTIFACT_DIR / "demo" / f"orchestration.{result.request_id}.json"

if hosted:
    print("routed through the hosted AgentCore runtime (DEMO_DEPLOY_ORCHESTRATOR=1):")
    print(f"  route            : {result.route}")
    print(f"  agent_runtime_arn: {result.runtime.agent_runtime_arn}")
    print(f"  runtime_session  : {result.trace.runtime_session_id}")
    print(f"  xray_trace_id    : {result.trace.xray_trace_id}")
    print(f"  reused           : {result.runtime.reused} "
          f"(reused runtimes are never deleted by notebook 99)")
    if result.reason:
        # A reason may carry the runtime's own log tail on several lines. Indent the
        # continuation so the traceback stays readable instead of wrapping into the
        # labels above it.
        _head, *_rest = result.reason.splitlines()
        print(f"  reason           : {_head}")
        for _line in _rest:
            print(f"                     {_line}")
    # The walkthrough: the request, the path, the answer. This is the slide-18 content, and
    # the hosted branch used to print arns and a reason without ever showing it.
    print(orchestrator.describe_route(result, request))
    if result.route == "cannot_route":
        # An empty session id means the invoke never completed, so the runtime was never
        # asked. Saying it "answered with nothing usable" in that case blames the agent for
        # a call that failed before it left the client.
        if not result.trace.runtime_session_id:
            print("\n  The runtime exists but was never successfully invoked: the call "
                  "failed before reaching it. See the reason above.")
        else:
            print("\n  The runtime answered, but with nothing a route could be read from. "
                  "See the reason above.")
        print("  It is recorded for notebook 99 teardown either way, so it will not be "
              "left running.")
else:
    if config.AWS.deploy_orchestrator:
        print("DEMO_DEPLOY_ORCHESTRATOR=1, but the hosted path was NOT reached; routed "
              "locally instead:")
        _head, *_rest = (result.reason or "(none recorded)").splitlines()
        print(f"  reason     : {_head}")
        for _line in _rest:
            print(f"               {_line}")
    else:
        print("routed locally (no AWS call; DEMO_DEPLOY_ORCHESTRATOR=0):")
    print(orchestrator.describe_route(result, request))
    print(f"\n  artifact   : {artifact}")
    if has_runtime:
        # Do not claim this run created it. The deploy also reaches here when it found an
        # existing runtime and the UPDATE failed, in which case the runtime predates this
        # run. Either way it is billable and needs recording; only the wording differs.
        print(f"\n  A runtime exists and is billable: {result.runtime.agent_runtime_arn}")
        print("  It is recorded below so notebook 99 can delete it."
              if not result.runtime.reused else
              "  It is marked reused, so notebook 99 will report it and leave it running.")

# Teardown receipt for the runtime, appended to the SAME apps receipt notebook 99 reads.
# 99 has always looked for an "orchestration" key that nothing wrote, so a deployed runtime
# billed on with no record of its id. A reused runtime (DEMO_ORCH_RUNTIME_ARN set) is
# recorded with reused=True so 99 reports it and leaves it alone.
#
# Keyed on `has_runtime`, not on whether the hosted route worked: a deploy that created the
# runtime and then failed its READY poll still leaves something billable, and that is
# exactly the case where nothing would have recorded its id.
if has_runtime:
    import dataclasses

    apps_receipt = config.update_receipt(
        apps_path, {"orchestration": dataclasses.asdict(result.runtime)})
    print(f"\nrecorded the runtime in {apps_path} for notebook 99 teardown")
    if result.runtime.reused:
        print("  reused=True, so notebook 99 will REPORT it and leave it running. It is "
              "recorded so you can find it, not so it gets deleted.")
