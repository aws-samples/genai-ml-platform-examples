# %% [markdown]
# # 04 - Publish the governed data product to the SageMaker Catalog
#
# **The scenario.** AnyCompany is a retailer running three AI applications on the same
# customer-support data:
#
# * a **customer chat assistant** (RAG) that answers shoppers' questions,
# * a **ticket triage model** (fine-tuned) that routes support tickets to the right queue,
# * a **refund agent** (tool use) that decides whether a return is allowed.
#
# All three depend on one shared source: the **AnyCompany Support Data Product**, made up
# of product descriptions, return policies, support tickets, and customer profiles (about
# 1,200 products and 3,000 tickets, and around 10,000 interactions a day).
#
# **The catch.** Each product has a *return class*, like standard 30-day or final sale,
# and that class is written inside the description text. It decides the correct triage
# queue and the correct refund answer. Now marketing rewrites 500 descriptions and moves
# those products to a new class. The correct answer just changed. An app reading the
# current data keeps up; an app trained on the old text, or caching it, quietly does not.
# Same product, different answers across the three apps. That is the problem one governed
# data product prevents, and it is what notebooks 05 and 06 measure.
#
# This notebook creates and publishes that product.
#
# ---
#
# **Goal:** Publish the governed dataset as one data product that every consumer can
# subscribe to, instead of each team keeping its own private copy.
#
# **What happens:** The notebook builds the governed source and uploads it to Amazon S3.
# It creates five member assets (three S3 object collections and two AWS Glue tables),
# bundles them into one data product, and publishes the listings. Then it waits for the
# product to go ACTIVE and subscribes the project to it. After that it stages the "before"
# world for contrast: three private copies, one per app, each at its own freshness. Keep
# the SageMaker Catalog UI open while it runs. The product and asset pages are the payoff.
#
# **Expected result:** One published data product in the catalog, with its five member
# assets all showing as **managed**. Managed matters: a subscription then grants real
# access on approval, not just a catalog listing. A publish receipt lands in
# `.demo_state/`, recording the id of everything created so notebook 99 can delete
# exactly that and nothing else.
#
# **Prerequisite: run this as the SMUS project role.** Creating assets and subscriptions
# needs Amazon DataZone *project membership*, which is separate from IAM permissions. An
# administrator role that is not a project member can still fail to create assets, for a
# membership reason that has nothing to do with the demo. Inside SMUS JupyterLab the
# kernel already runs as the project role; the identity cell below prints the caller ARN
# so you can confirm this before anything is created.
#
# Running from a local kernel instead? Name your profile with `DEMO_AWS_PROFILE` in
# `demo_local.env` (copy it from `demo_local.env.example`). A notebook kernel does not
# inherit a shell `AWS_PROFILE` export, so it has to be told somewhere, and that file is
# gitignored. The setup cell leaves it empty, because a profile name only means something
# on the machine it was configured on. The AWS settings are read once, when the package is
# imported, so if you change the profile later, restart the kernel and run from the top.
# Same for the namespace below.
#
# **Prerequisite: pick a namespace if others share this domain.** This notebook creates
# catalog objects by name, and it cleans up objects that share a name with the ones it
# publishes. Run it with the default empty namespace and it will take over the shared
# demo objects, which is correct if you own them and destructive if you do not. Set
# `DEMO_NAMESPACE` to your initials in the setup cell below and you get your own five
# assets, your own data product, your own S3 prefix, and your own knowledge base in
# notebook 05. Use the same value in 05, 06 and 99.
#
# **Two terms used below:**
# * **Managed asset:** an asset SMUS knows how to grant access to automatically. Glue
#   tables become managed by being imported through the project's Glue data source; S3
#   collections become managed by carrying the project's S3 connection. Unmanaged assets
#   still appear in the catalog, but a subscription to them grants no real access.
# * **v1 vs v2:** v1 is the original dataset; v2 is the governed source after the
#   marketing rewrite. The data product publishes **v2** (the correct, current data),
#   and v1 is materialised only to seed the stale per-consumer copies in the contrast step.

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


# Self-configuring: set these in-process so no shell exports are needed in JupyterLab.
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
# YOUR DOMAIN, YOUR PROJECT, YOUR BUCKET. Fill these in, or export them before starting
# the kernel (see env.example.sh). There are deliberately no defaults: they identify an
# account, and the three lines below used to carry the author's, so anyone who ran this
# cell unedited got an AccessDenied about a domain id they had never seen. Find the
# domain and project ids in the SageMaker Unified Studio URL, and the bucket in the
# domain's details page.
os.environ.setdefault("DEMO_DOMAIN_ID", "")
os.environ.setdefault("DEMO_PROJECT_ID", "")
os.environ.setdefault("DEMO_BUCKET", "")
# CREDENTIALS. Empty, because a profile name is per-machine: this was the author's own
# profile, which named nothing on anyone else's machine and printed a banner line about
# a profile the reader had never heard of. Set DEMO_AWS_PROFILE in demo_local.env for a
# LOCAL kernel (a kernel does NOT inherit a shell AWS_PROFILE export, so it has to be
# told somewhere). Inside SMUS JupyterLab leave it empty: no named profiles exist and the
# kernel already IS the project role, so the ambient credentials are the right ones. An
# absent profile is ignored rather than fatal, and the "aws profile" banner line says
# which identity was actually used. Note a local profile that is not a DataZone project
# member can still fail to create assets or subscribe, so expect a partial publish; the
# identity cell below prints the resolved profile and caller ARN before anything is
# created. See RUNBOOK.md.
os.environ.setdefault("DEMO_AWS_PROFILE", "")
# YOUR OWN COPY. Put your initials here (lowercase letters, digits, underscore) and every
# object this notebook creates carries that namespace: the five asset names, the Glue
# table names, the data product name, the S3 prefix, and the knowledge base notebook 05
# builds. Nothing it touches is shared, so nothing an earlier run published can be
# overwritten or deleted. Empty means the shared demo objects. Use the SAME value in
# notebooks 05, 06 and 99.
os.environ.setdefault("DEMO_NAMESPACE", "")

from reinvent_demo import aws, config, source  # noqa: E402

print(config.banner())
if config.IS_LOCAL:
    raise SystemExit("This notebook is aws-mode only. Set DEMO_MODE=aws and re-run.")
# Stop here, naming the variables, rather than later inside a boto3 call about a resource
# that belongs to someone else.
config.require_aws_settings()

# %% [markdown]
# ## Step 1 - Verify the AWS identity
#
# Check who you are before anything gets created. The next cell prints your AWS identity
# and confirms the domain, project, and bucket are set. Nothing is created here. Look at
# the printed `arn`: it should be the SMUS project role. If it is an administrator role
# instead, the publish steps below will only partly work.

# %%
import json  # noqa: E402

print(json.dumps(config.whoami(), indent=2))
missing = config.require_aws_config()
if missing:
    raise SystemExit(f"missing required config: {missing}")

# %% [markdown]
# ## Step 2 - Create and publish the data product
#
# This is the main event. The next cell writes the governed v2 source, uploads it to
# Amazon S3, and creates the five member assets as managed. It bundles them into one data
# product, publishes the listings, and waits for the product to go ACTIVE. Then it
# subscribes the project and clears out any duplicates left by an earlier run. Read the
# printed summary top to bottom: every asset and the product should say
# `listing_active=True` and `MANAGED`. Safe to re-run. The receipt lands in
# `.demo_state/`, under a filename carrying your namespace.
#
# Clearing out duplicates is the step that makes your namespace matter. It deletes every
# other asset sharing a published name, so without a namespace it would delete the assets
# an earlier run published. With one, there is nothing of anyone else's to match.

# %%
# The governed data product IS the promoted source (v2). Consumers that subscribe to it
# read the correct, current descriptions -- that is the whole point. v1 is materialised
# only to seed the fragmented world's stale per-consumer copies below.
v2 = source.generate(config.DATA_VERSION_AFTER)
v2_dir = config.DATA_DIR / config.DATA_VERSION_AFTER
source.write(v2, v2_dir)
print(f"materialised governed v2 -> {v2_dir}")

gp = aws.GovernedProductAWS()
steps = aws.build_and_publish(gp, config.DATA_VERSION_AFTER, v2_dir)

print("\n=== publish summary ===")
print(f"database        : {steps['database'].get('resolved')}")
print(f"S3 upload       : {steps['upload']['objects']} objects -> {steps['upload']['root']}")
lf = steps.get("lf_location") or {}
print(f"LF location     : registered={lf.get('registered')} "
      f"{'(covered by ' + lf['covered_by'] + ')' if lf.get('covered_by') else ''}")
mi = steps.get("managed_import") or {}
print(f"managed import  : data_source={mi.get('data_source')} run={mi.get('run')}")
for name, c in steps["collections"].items():
    managed = "MANAGED" if c.get("s3_connection") else "unmanaged"
    print(f"collection      : {name}  asset={c['id']}  {managed}  "
          f"listing_active={c['listing'].get('active')}")
for name, t in steps["tables"].items():
    a = t["asset"]
    managed = "MANAGED" if a.get("managed") else "unmanaged"
    print(f"table           : {name}  asset={a['id']}  {managed}  "
          f"listing_active={t['listing'].get('active')}")
    print(f"                  LOCATION {t.get('location')}")
dp = steps["data_product"]
print(f"data product    : {dp['name']}  id={dp['id']}  listing_active={dp['listing'].get('active')}")
print(f"subscription    : {steps.get('subscription')}")
dd = steps.get("dedupe") or {}
removed = sum(len(v) for v in (dd.get("removed") or {}).values())
print(f"dedupe          : removed {removed} stale duplicate listing(s)")

receipt = config.publish_state_path()
receipt.write_text(json.dumps(steps, indent=2, default=str))
print(f"\nwrote {receipt}")

# %% [markdown]
# ## Step 3 - Recreate the old, ungoverned setup (so we have something to compare against)
#
# Steps 1 and 2 built the good version: one governed product every app subscribes to. Now
# we build the bad version on purpose. Why? So notebooks 05 and 06 have something to
# compare against. This is the messy setup most teams have before they govern the data.
#
# Back then, each app kept its **own private copy** and refreshed on its own schedule, so
# the copies drifted apart. The next cell recreates that by writing three separate copies
# to S3:
#
# * **chat** gets the current data (v2),
# * **triage** and **refund** get the old data (v1), like apps that never picked up the
#   marketing rewrite.
#
# So chat is fresh and the other two are stale. Ask the same product of each app and you
# get different answers. That is exactly what the governed product fixes.
#
# Nothing here touches the catalog. These are plain files in S3, used only for the
# comparison. The cell prints each copy with its app name, data version, and location.

# %%
v1 = source.generate(config.DATA_VERSION_BEFORE)
v1_dir = config.DATA_DIR / config.DATA_VERSION_BEFORE
source.write(v1, v1_dir)
print(f"materialised v1 (for stale copies) -> {v1_dir}")

# fragmented world: one physical copy per consumer at its own freshness
FRAGMENTED = {"chat": config.DATA_VERSION_AFTER,      # fresh RAG index
              "triage": config.DATA_VERSION_BEFORE,   # stale fine-tune
              "refund": config.DATA_VERSION_BEFORE}   # stale tool cache
ver_dir = {config.DATA_VERSION_BEFORE: v1_dir, config.DATA_VERSION_AFTER: v2_dir}
print("fragmented per-consumer copies:")
for consumer, ver in FRAGMENTED.items():
    root = config.AWS.copy_prefix(consumer, ver)
    upc = gp.upload_dir(ver_dir[ver], root)
    print(f"  {consumer:7s} ({ver}) -> {upc['objects']} objects -> {upc['root']}")

# %% [markdown]
# ## Step 4 - Validate the access configuration
#
# Did anything publish but quietly fall back to unmanaged? This step checks. The next cell
# confirms each S3 collection has a connection ID (without one, a subscription grants no S3
# access) and that each Glue table imported as managed. It also prints any non-fatal
# discovery warnings. You want an all-clear. A warning names the exact asset or setting
# that needs attention.

# %%
no_conn = [n for n, c in steps["collections"].items() if not c.get("s3_connection")]
if no_conn:
    print("WARNING: no S3 connectionId resolved for these collections (they will show as")
    print("         UNMANAGED and a subscription grants NO S3 access):")
    for n in no_conn:
        print(f"  - {n}")
    print("  Expected only if the data is not under the project's S3 connection location")
    print("  or the caller is not the SMUS project role -- check the caller ARN above.")
else:
    print(f"all {len(steps['collections'])} collections have an S3 connectionId "
          "(MANAGED -- subscription will grant S3 access)")

unmanaged_tables = [n for n, t in steps["tables"].items() if not t["asset"].get("managed")]
if unmanaged_tables:
    print("\nWARNING: these Glue tables did NOT import as managed assets (fell back to")
    print("         hand-built, UNMANAGED):")
    for n in unmanaged_tables:
        print(f"  - {n}")
    # Says what it observed, not what it assumes. This read "check that the Glue data
    # source exists and the caller is the project role", which sounds authoritative and
    # was wrong the first time it fired: the import had succeeded and the asset simply
    # was not in the search index yet, so the real answer was "run it again". Both of the
    # stated causes fail EVERY table, so the count tells you which situation you are in.
    print(f"  {len(unmanaged_tables)} of {len(steps['tables'])} tables fell back.")
    if len(unmanaged_tables) < len(steps["tables"]):
        print("  Some tables DID import, so the data source and the caller are fine. The")
        print("  asset search is eventually consistent and this one had not appeared yet.")
        print("  Re-running this notebook usually resolves it. An unmanaged asset grants")
        print("  no Lake Formation access on subscription, so do not publish over it:")
        print("  delete the duplicate unmanaged asset in the catalog, or re-run.")
    else:
        print("  NO table imported, which points at the setup rather than at timing:")
        print("  check the project's Glue data source exists for this database and that")
        print("  the caller is the SMUS project role (see the caller ARN above).")
else:
    print(f"all {len(steps['tables'])} Glue tables imported as MANAGED assets "
          "(externalIdentifier = Glue table ARN)")

for name, t in steps["tables"].items():
    g = t.get("grant") or {}
    if not g.get("granted"):
        print(f"WARNING: {name} Lake Formation grant not applied: {g.get('reason')}")

warnings = steps.get("warnings") or []
if warnings:
    print(f"\n{len(warnings)} non-fatal discovery warning(s):")
    for w in warnings:
        print(f"  [{w['where']}] {w['error']}")
        if w.get("consequence"):
            print(f"      -> {w['consequence']}")
else:
    print("\nno discovery warnings")

# %% [markdown]
# ## See the data product in SageMaker Unified Studio
#
# Now go look at what you built. The product is published, so it has a real page in the
# catalog UI.
#
# 1. Open **SageMaker Unified Studio**, sign in to the domain, and open your project (the
#    same one this notebook published into).
# 2. In the left navigation, go to **Discover**, then **Catalog**.
# 3. Search for **AnyCompany Support Data Product** and open it.
#
# On the product page, look for three things:
#
# * the **five member assets** in the one product. Three S3 object collections
#   (`product_descriptions`, `support_tickets`, `return_policies`) and two Glue tables
#   (`triage_labels`, `customer_profiles`).
# * each asset marked **managed**. That is what turns a subscription into real access.
# * your project listed as a **subscriber**, because the notebook subscribed itself.
#
# Open an asset to see its schema. This one product is what the three apps read in the
# next notebook, instead of the private copies from Step 3.
#
# %% [markdown]
# ## Troubleshooting and next steps
#
# **If the data product listing never goes ACTIVE:** a publish can be accepted and then
# silently never finish (a known SMUS behaviour). If `listing_active` is False, change
# `DEMO_DATA_PRODUCT_NAME` to force a fresh entity and re-run the publish step. You can
# reuse the existing member assets; they do not need to be rebuilt.
#
# **Next:** `05_aws_consumers_and_drift` subscribes to this published product and runs the
# three consumers against it with real Amazon Bedrock inference, reproducing the drift the
# governed product is designed to prevent.
