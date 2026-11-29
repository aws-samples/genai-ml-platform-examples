# %% [markdown]
# # 99 - Cleanup: stop the billable backends, and optionally unpublish the data product
#
# **Runs in:** SMUS JupyterLab, as the project role
#
# There are two different kinds of cleanup here, and you usually want only one of them.
#
# **The backends cost money** (Step 2): the managed knowledge base, the Qwen endpoint on a
# GPU instance, and the AgentCore orchestration runtime all bill for as long as they exist.
# This step runs every time.
#
# **The catalog is reusable** (Step 1): the published data product, its five member assets
# and the project's subscription cost nothing to keep, and notebooks `05` and `06` read
# them on every run. Deleting them means running `04` again before you can demo anything.
# So this step is **off by default**, behind `DELETE_CATALOG`.
#
# **Two switches, both at the top of the next cell:**
#
# * `DRY_RUN = True` (default) lists exactly what would be deleted and changes nothing.
#   Read that output, then set `DRY_RUN = False` and re-run.
# * `DELETE_CATALOG = False` (default) keeps everything `04` published. Set it to `True`
#   only when you want the catalog gone, for example to re-publish from scratch or to
#   clear a namespace you are finished with.
#
# Glue tables and S3 objects are never deleted by either step: they are cheap, and the
# governed bytes are what `05` and `06` read.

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

from reinvent_demo import apps, aws, config, orchestrator  # noqa: E402

DRY_RUN = True  # <- set to False after reading the dry-run output

# Keep what notebook 04 published. Notebooks 05 and 06 read the data product and its
# assets on every run, and keeping them costs nothing, so unpublishing is opt-in rather
# than the default. Set True only to re-publish from scratch or to clear a namespace you
# are done with -- and note 04 has to run again before 05 or 06 will work.
DELETE_CATALOG = False

# %%
steps_path = config.publish_state_path()
if not DELETE_CATALOG:
    # The default. Report what is being kept rather than printing nothing, so the output
    # distinguishes "deliberately preserved" from "this step silently did not run".
    print("KEEPING the catalog objects (DELETE_CATALOG = False).")
    print(f"  namespace : {config.NAMESPACE or '(none - the shared demo objects)'}")
    print(f"  product   : {config.DATA_PRODUCT_NAME}")
    if steps_path.exists():
        _kept = json.loads(steps_path.read_text())
        _assets = (_kept.get("assets") or {})
        print(f"  receipt   : {steps_path.name}")
        print(f"  assets    : {len(_assets)} member asset(s) published")
    else:
        print(f"  receipt   : {steps_path.name} not on this machine, so nothing is listed")
        print("              (04 writes it where it runs; this does not affect anything)")
    print()
    print("  Notebooks 05 and 06 read these on every run. Set DELETE_CATALOG = True only")
    print("  to unpublish, and remember 04 must run again before 05 or 06 will work.")
    print()
    print("  Step 2 below still tears down the billable backends.")
elif not steps_path.exists():
    # SKIP, do not exit. This used to `raise SystemExit`, which killed the whole notebook
    # and so skipped Step 2 as well -- and Step 2 is the one that deletes the BILLABLE
    # resources (the knowledge base, the GPU endpoint, the AgentCore runtime). The catalog
    # objects this step removes are cheap and reused across runs, so a missing receipt here
    # must not stand between you and turning off the meter.
    print(f"SKIPPING the catalog teardown: {steps_path.name} is not in {config.STATE_DIR}")
    print()
    print("  Notebook 04 writes that receipt WHERE IT RAN. If you published from SMUS")
    print("  JupyterLab (the usual case, since creating assets needs the project role),")
    print("  the receipt is in that environment's .demo_state, not here. Either run this")
    print("  notebook there, or copy the file across.")
    print()
    print(f"  Namespace in effect: {config.NAMESPACE or '(none)'}. A receipt written under")
    print("  a different DEMO_NAMESPACE has a different filename, so check for")
    print(f"  aws_publish*.json in {config.STATE_DIR} before assuming 04 never ran.")
    print()
    print("  Step 2 below is unaffected and still runs.")
else:
    steps = json.loads(steps_path.read_text())

    gp = aws.GovernedProductAWS()
    result = aws.cleanup(gp, steps, dry_run=DRY_RUN)

    print(f"DRY_RUN = {DRY_RUN}\n")
    for a in result["actions"]:
        print(" ", a)
    if DRY_RUN:
        print("\nNothing was deleted. Set DRY_RUN = False and re-run to apply.")

# %% [markdown]
# ## Step 2 - Tear down the notebook 05 application backends
#
# Notebook 05 can create three billable resources when its cost guards are on: a managed
# knowledge base (the service-managed retrieval store the chat assistant queries), a Qwen
# endpoint deployed through SageMaker JumpStart (the ticket triage model), and an
# orchestration runtime hosted on Amazon Bedrock AgentCore (the slide-18 supervisor). This
# step reads the handles notebook 05 recorded in `.demo_state/` under your namespace, and
# deletes
# those resources. Nothing else.
#
# The receipt only lists a resource this demo actually created. If a guard was off, or a
# resource was reused from one you already had, the receipt is empty or the reused resource
# is marked, so nothing gets deleted here.
#
# Same safety rule as above. Starts in `DRY_RUN = True`: it prints what it would delete and
# changes nothing. A reused endpoint is never deleted. Read the output, then set
# `DRY_RUN = False` and re-run to apply.

# %%
apps_path = config.apps_state_path()
if not apps_path.exists():
    print(f"no {apps_path} -- notebook 05 created no application backends; "
          "nothing to tear down")
else:
    receipt = json.loads(apps_path.read_text())
    print(f"DRY_RUN = {DRY_RUN}\n")

    kb = receipt.get("knowledge_base")
    if kb:
        print("knowledge base:")
        kb_result = apps.teardown_chat_kb(kb, dry_run=DRY_RUN)
        for a in kb_result["actions"]:
            print("  ", a)
        if not kb_result["actions"]:
            print("   (no knowledge base handle to act on)")
    else:
        print("knowledge base: none recorded; nothing to delete")

    ep = receipt.get("triage_endpoint")
    if ep:
        print("\ntriage endpoint:")
        if ep.get("reused") is True:
            print(f"   reused endpoint {ep.get('endpoint_name')!r}; never deleted")
        else:
            ep_result = apps.teardown_triage_endpoint(ep, dry_run=DRY_RUN)
            if ep_result.get("skipped"):
                print(f"   {ep_result['skipped']} "
                      f"({ep_result.get('endpoint_name')!r})")
            for a in ep_result.get("actions", []):
                print("  ", a)
    else:
        print("\ntriage endpoint: none recorded; nothing to delete")

    orch = receipt.get("orchestration")
    if orch:
        print("\norchestration runtime:")
        handle = orchestrator.RuntimeHandle(
            agent_runtime_id=orch.get("agent_runtime_id", ""),
            agent_runtime_arn=orch.get("agent_runtime_arn", ""),
            endpoint_name=orch.get("endpoint_name", "default"),
            s3_bucket=orch.get("s3_bucket", ""),
            s3_prefix=orch.get("s3_prefix", ""),
            role_arn=orch.get("role_arn", ""),
            reused=orch.get("reused", False),
        )
        orch_result = orchestrator.teardown_orchestrator(handle, dry_run=DRY_RUN)
        for a in orch_result["actions"]:
            print("  ", a)
        if not orch_result["actions"]:
            print("   (no orchestration runtime handle to act on)")
    else:
        print("\norchestration runtime: none recorded; nothing to delete")

    if DRY_RUN:
        print("\nNothing was deleted. Set DRY_RUN = False and re-run to apply.")
