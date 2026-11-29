"""The three notebook-05 consumer apps, each on its own serving stack.

Notebook 05 replaces "one Nova model called three ways" with three genuinely distinct
applications that all read the one v2 governed product:

    chat    Amazon Bedrock AgentCore MANAGED KNOWLEDGE BASE. This code creates the KB and
            ingests one document per product from the v2 descriptions, then answers with
            the `retrieve` API (no agent, no runtime deployed).
    triage  A SageMaker JumpStart Qwen3 real-time ENDPOINT
            (huggingface-reasoning-qwen3-4b-instruct-2507, used text-only), invoked
            through its endpoint handle.
    refund  Amazon Bedrock Nova with TOOL USE, where the product-lookup tool reads a
            product's return class from the v2 governed dict.

Each app follows the `training.py` shape: guarded setup that, with its cost guard off,
returns a plan and creates nothing, and with the guard on lazily imports the SDK and
acts. Any backend that is unavailable falls back to the existing Bedrock Converse path in
`bedrock.py` (`chat_answer`, `triage_classify`, `refund_decide`), so the notebook still
runs end to end. The honesty helpers (`bedrock._extract_bool`, `bedrock.HOW_*`,
`consumers.parse_strict`, `consumers.est_tokens`) are reused, never duplicated.

This module is import side-effect free and boto3-free at import time: any boto3 /
SageMaker SDK import is lazy, inside a function that only runs on a guard-on branch, so
importing `apps` in local mode makes no AWS call (tasks 4-6 fill in those functions).
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

# Reuse, do not duplicate: bedrock is the Converse fallback target + HOW_* + _extract_bool;
# config carries the cost guards and identifiers; consumers carries the parsers +
# est_tokens. None of these touch AWS at import (config imports boto3 lazily).
from . import bedrock, config, consumers, demo_capture  # noqa: F401  (reused by tasks 4-6)


@dataclass
class BackendStatus:
    """Whether an app's real backend is usable this run, and why not if not.

    `available=False` is normal, not an error: it is the guard-off plan-only path and the
    unreachable-backend path, both of which fall back to Converse. `reason` is human text
    for the notebook to print. `plan` carries the exact create/deploy call that would run
    when the guard is on (non-empty on a guard-off status). `handle` carries the ids/arns
    of resources actually created or reused (empty until a guard-on branch creates one).
    """

    name: str                                    # "chat" | "triage" | "refund"
    available: bool
    reason: str = ""                             # named cause when not available
    plan: dict = field(default_factory=dict)
    handle: dict = field(default_factory=dict)   # ids/arns of created or reused resources


def _guard_off_plan(name: str, plan: dict, guard_var: str) -> BackendStatus:
    """Uniform "cost guard disabled" result: creates nothing, prints nothing here.

    Mirrors `training.launch_finetune`'s plan-shaped return: the caller gets the exact
    plan it would have run plus the guard that was off, so the notebook can print the plan
    and fall back to Converse. `available=False`, the provided (non-empty) `plan`, and an
    empty `handle`.
    """
    return BackendStatus(
        name=name,
        available=False,
        reason=f"{guard_var} is off (default); plan-only, created nothing",
        plan=plan,
        handle={},
    )


# --------------------------------------------------------------------------
# 3. Refund_App: Amazon Bedrock Nova with tool use over the v2 catalog data
# --------------------------------------------------------------------------
#
# The refund agent decides a refund by calling Nova with a single tool,
# `product_lookup`, whose implementation reads a product's return class from the v2
# governed dict (never an in-prompt dict, Req 3.2, 3.3). Nova is the tool-use model here
# because Converse tool use is not supported for Qwen3, so this app is unaffected by that
# Qwen3 limitation.
#
# Honesty rule (Req 3.5, 7.1, 7.3): an unknown product OR a final turn with no readable
# verdict yields `refund_approved=None` with `HOW_UNDETERMINED` -- a Miss. The verdict is
# read with `bedrock._extract_bool`, which has no `default` parameter, so the answer is
# never derived from ground truth and a Miss is never a wrongly approved refund.

# The toolConfig shape passed to the runtime Converse call. This matches the shape
# `bedrock.converse_tool` forwards as `toolConfig=` verbatim (a dict with a "tools" list of
# {"toolSpec": {...}} entries), and the TOOL_CONFIG the converse_tool test asserts against.
PRODUCT_LOOKUP_TOOL = {
    "tools": [{
        "toolSpec": {
            "name": "product_lookup",
            "description": "Look up a product's return class from the governed catalog.",
            "inputSchema": {"json": {
                "type": "object",
                "properties": {"product_id": {"type": "string"}},
                "required": ["product_id"],
            }},
        }
    }]
}


def make_product_lookup(products_v2: dict[str, dict]):
    """Build the `product_lookup` tool implementation, closing over the v2 governed dict.

    `products_v2` is the dict returned by `aws_run.read_governed_product` (Req 3.2, 3.3 --
    the return class comes from the governed read, never an in-prompt dict). The returned
    closure has the `tool_impl(name, tool_input) -> dict` shape `bedrock.converse_tool`
    calls: for a known `product_id` it returns `{"product_id", "return_class"}` read from
    `products_v2`; for an absent id it returns `{"error": "unknown product"}`. It never
    fabricates a class -- an unknown id drives a Miss upstream (Req 3.5).
    """

    def tool_impl(name: str, tool_input: dict) -> dict:
        product_id = (tool_input or {}).get("product_id")
        product = products_v2.get(product_id)
        if product is None:
            return {"error": "unknown product"}
        return {"product_id": product_id, "return_class": product["return_class"]}

    return tool_impl


def refund_decide_tooluse(ticket: dict, products: dict[str, dict], policy_text: str,
                          *, model_id: str | None = None) -> tuple[dict, consumers.Usage]:
    """Decide a refund with Amazon Bedrock Nova tool use (Req 3.1).

    Runs `bedrock.converse_tool` with `PRODUCT_LOOKUP_TOOL` and
    `make_product_lookup(products)`, so Nova requests `product_lookup(product_id)`, the
    tool returns the return class from WHICHEVER snapshot the caller passed, and Nova
    returns a final verdict. The verdict is read from the final text with
    `bedrock._extract_bool` (no `default`, so an unreadable answer is never gold-derived).

    `products` is deliberately not named for a version. This path used to assume the
    governed product and report `tool_snapshot_version` as the literal "v2", which meant
    the fragmented pass could not use it and had to run a different code path instead.
    That put the serving mechanism inside a column meant to vary only by data version:
    the refund cost row read "regressed -574%" because the governed side ran a two-turn
    tool loop while the current side ran one call, and no one could tell from the board
    how much of any delta was the data. Both passes can now run this same loop over their
    own snapshot, and the version is read from that snapshot.

    The returned decision dict matches `bedrock.refund_decide` EXACTLY in keys:
    `{"ticket_id", "product_id", "refund_approved": bool|None, "answer_how", "reason",
    "return_class", "tool_snapshot_version"}`.

    A final turn with no readable verdict sets `refund_approved=None` with
    `HOW_UNDETERMINED` -- a Miss, never a wrongly approved refund (Req 3.5, 7.1, 7.3). An
    unknown product likewise yields no readable class for Nova to state, so the same Miss
    path applies.

    Usage is built from the `ConverseResult` the same way `bedrock.refund_decide` does, by
    reusing `bedrock._usage_from` with the system prompt as the stable-prefix hint, so the
    cost model reads tokens identically to the Converse refund path.

    The tool-use loop's availability is the caller's concern: if `converse_tool` cannot
    reach Bedrock it raises, and the caller (`aws_run.run_pass`, task 8) prints the reason
    and falls back to `bedrock.refund_decide` (Req 3.4). This function does not swallow that
    error.
    """
    system = ("You are AnyCompany's refund agent. Decide whether to approve a refund. "
              "First call the product_lookup tool with the product_id to get the "
              "product's return class from the governed catalog, then apply the policy. A "
              f"refund is approved ONLY when the return class is {config.REFUNDABLE_CLASS}. "
              "Answer in "
              'one line, then a new line with STRICT JSON: {"refund_approved": true|false}.')
    user = (f"RETURN POLICY\n{policy_text[:500]}\n\n"
            f"PRODUCT ID\n{ticket['product_id']}\n\n"
            f"TICKET\n{ticket['transcript']}")

    final_text, res = bedrock.converse_tool(
        system, user, PRODUCT_LOOKUP_TOOL, make_product_lookup(products),
        model_id=model_id)

    got = bedrock._extract_bool(final_text, "refund_approved")
    # The governed return class the product_lookup tool actually returned.
    #
    # This is the whole claim of the beat -- "the tool returns the CURRENT return class
    # from the governed v2 data" -- and the decision dict did not carry it. So a printed
    # result could say refund_approved=false and show nothing about WHY, leaving the one
    # fact that justifies the answer invisible. Read from the recorded tool calls rather
    # than looked up again, so it is the value the model was actually given.
    returned_class = ""
    looked_up_id = ""
    for call in getattr(res, "tool_calls", []) or []:
        if call.get("name") == "product_lookup":
            returned_class = str((call.get("output") or {}).get("return_class", "") or "")
            looked_up_id = str((call.get("output") or {}).get("product_id", "") or "")
            if returned_class:
                break
    # The version of the snapshot the tool read, taken FROM that snapshot.
    #
    # This was the literal "v2", on the assumption that this path only ever runs against
    # the governed product. That assumption is what forced the fragmented pass to use a
    # different code path entirely -- it could not report running on v1 -- which bundled
    # the serving mechanism into a column meant to vary only by data version, and left
    # the refund cost row looking like governance had tripled it. One hardcoded string
    # held that arrangement in place.
    #
    # Read from the dict rather than from the tool observation, because adding a field to
    # the observation would change what the model is shown and therefore the tokens it is
    # billed for. Absent tag reports "?", the same as the Converse path, instead of
    # guessing a version.
    snapshot = products.get(looked_up_id or ticket.get("product_id", "")) or {}
    snapshot_version = str(snapshot.get("_version", "") or "?")
    decision = {
        "ticket_id": ticket["ticket_id"],
        "product_id": ticket["product_id"],
        "refund_approved": got.value,
        "answer_how": got.how,
        # Prose only. The system prompt asks for a line of reasoning THEN strict JSON, and
        # the model often returns the JSON alone, which is a verdict and not a reason.
        "reason": bedrock.summary_line(final_text, prefer_prose=True),
        "return_class": returned_class,
        "tool_snapshot_version": snapshot_version,
    }

    # Demo artifact (slide 17): the product_lookup tool-call log behind this decision.
    # Best-effort for DISPLAY only -- capture errors are recorded as data, never raised,
    # so the graded decision above is unaffected.
    try:
        calls = [demo_capture.ToolCall(name=c.get("name", ""),
                                       tool_use_id=c.get("tool_use_id", ""),
                                       input=c.get("input", {}) or {},
                                       output=c.get("output", {}) or {})
                 for c in getattr(res, "tool_calls", []) or []]
        demo_capture.capture_refund_tool_log(
            ticket["ticket_id"], ticket["product_id"], decision, calls)
    except Exception as exc:  # noqa: BLE001  display-only; reason recorded as data
        demo_capture.capture_refund_tool_log(
            ticket["ticket_id"], ticket["product_id"], decision, [],
            capture_error=f"{type(exc).__name__}: {exc}"[:200])
    return decision, bedrock._usage_from(res, consumers.est_tokens(system))


# --------------------------------------------------------------------------
# 1. Chat_App: Amazon Bedrock AgentCore managed knowledge base
# --------------------------------------------------------------------------
#
# The chat assistant answers the return-eligibility question from an AgentCore MANAGED
# knowledge base (service-managed storage, indexing, and retrieval, no vector store to
# provision) that this code creates. A MANAGED knowledge base does NOT accept a CUSTOM
# data source or inline `ingest_knowledge_base_documents` -- that combination raises
# `ValidationException: Unsupported data source type for MANAGED knowledge base type`.
# The supported shape is a MANAGED_KNOWLEDGE_BASE_CONNECTOR data source pointing at S3,
# then an ASYNC ingestion job that indexes those S3 objects. The S3 connector reads the
# SAME governed bytes notebook 04 published to `config.AWS.governed_prefix(v2)` in the
# demo bucket (Req 1.1, 4.1), so chat retrieves over the one governed product, not a copy.
#
# Create + data source + ingestion go through the `bedrock-agent` client; the query at
# answer time goes through the `bedrock-agent-runtime` `retrieve` API only (no
# `retrieve_and_generate`, no agent, no runtime deployed, Req 1.2, 1.3).
#
# Honesty rule (Req 7.1, 7.3): a retrieval that yields no readable verdict sets
# `refund_eligible=None` with `HOW_UNDETERMINED` -- a Miss. The verdict is read from the
# retrieved passage text with `bedrock._extract_bool`, which has no `default`, so the
# answer is never derived from ground truth.


def _wait_kb_active(agent, kb_id: str, *, timeout_s: float = 300.0,
                    poll_s: float = 5.0) -> str:
    """Poll the managed KB until it leaves CREATING/UPDATING, returning the terminal status.

    A managed KB is CREATING for a while after `create_knowledge_base` returns, so calling
    `create_data_source` immediately raises `ConflictException: The Knowledge Base is not
    in a valid status`. This waits for ACTIVE first, mirroring the bounded-poll style
    `aws.py` uses for data-product listings (fixed attempts, sleep between polls, reason
    recorded as data, never `except Exception: pass`).

    Reads status at the documented boto3 shape
    `get_knowledge_base(knowledgeBaseId=...) -> {"knowledgeBase": {"status": ...}}`.
    ACTIVE is success; any status containing "FAIL" (FAILED / DELETE_UNSUCCESSFUL) is a
    terminal failure returned as-is; CREATING/UPDATING keep the loop going; a poll error is
    returned as a synthetic terminal status string rather than raised. On timeout the last
    observed status is returned (or a "timeout" marker if nothing was read).
    """
    tries = max(1, int(timeout_s / poll_s))
    last = "UNKNOWN"
    for i in range(tries):
        try:
            resp = agent.get_knowledge_base(knowledgeBaseId=kb_id)
        except Exception as exc:  # noqa: BLE001  poll error recorded as data, not raised
            return f"poll error: {type(exc).__name__}: {exc}"[:160]
        last = (resp.get("knowledgeBase") or {}).get("status") or "UNKNOWN"
        if last == "ACTIVE":
            return last
        if "FAIL" in last:  # FAILED / DELETE_UNSUCCESSFUL -> terminal, stop waiting
            return last
        # CREATING / UPDATING (or anything else non-terminal): wait and re-poll, but not
        # after the final attempt.
        if i < tries - 1:
            time.sleep(poll_s)
    return f"timeout after {timeout_s:g}s (last status: {last})"


def _bucket_owner_account_id(cfg) -> str:
    """Resolve the S3 bucket owner account id the managed S3 connector requires.

    Prefer the caller's real account from STS get_caller_identity (one lazy call through
    the region-pinned session); fall back to the trailing 12-digit account id in the demo
    bucket name (the DEMO_BUCKET layout ends in ...-<account_id>). Returns "" if neither
    resolves, in which case the caller surfaces the create failure and falls back.
    """
    try:
        acct = config.aws_session().client("sts").get_caller_identity().get("Account")
        if acct:
            return acct
    except Exception:  # noqa: BLE001  fall back to the bucket-name suffix
        pass
    import re
    m = re.search(r"(\d{12})$", cfg.bucket or "")
    return m.group(1) if m else ""


def _managed_s3_data_source_config(cfg, bucket_owner_account_id: str) -> dict:
    """Build the MANAGED_KNOWLEDGE_BASE_CONNECTOR (S3) dataSourceConfiguration.

    A MANAGED knowledge base ingests from a service-managed connector, NOT a CUSTOM inline
    data source. The S3 connector points at the demo bucket, whose governed prefix
    (`cfg.governed_prefix(config.DATA_VERSION_AFTER)`) holds the SAME v2 bytes notebook 04
    published (Req 1.1, 4.1).

    -----------------------------------------------------------------------------------
    DESIGN-TIME: single boto3-version-sensitive block. `connectorParameters` is a free-form
    `Document` in the installed boto3, so botocore does not validate its inner keys and the
    schema has to come from the service documentation rather than the model.

      * CONFIRMED against the installed model: DataSourceType includes
        `MANAGED_KNOWLEDGE_BASE_CONNECTOR` and `S3`; the connector config lives under
        `managedKnowledgeBaseConnectorConfiguration.connectorParameters` (a Document).
      * CONFIRMED via live CreateDataSource failureReasons: the S3 connector's
        `connectionConfiguration` REQUIRES `bucketOwnerAccountId` (a null value fails
        validation: "Member must not be null"). It is resolved from the caller's STS
        account id, falling back to the trailing account id in the bucket name.
      * CONFIRMED against the Bedrock User Guide, "Amazon S3" managed connector
        (bedrock/latest/userguide/kb-managed-ds-s3.html, "Connector parameters"): prefix
        scoping is `filterConfiguration.inclusionPrefixes`, a list of key prefixes. It is a
        SIBLING of `connectionConfiguration` inside `connectorParameters`, not a field
        within it. This resolves what an earlier revision recorded as NOT CONFIRMED and
        had defaulted to bucket-level ingestion for.

    Scoping to the governed prefix is not an optimisation, it is required here. DEMO_BUCKET
    is normally the SMUS platform domain-resources bucket, which is SHARED across the whole
    domain. Bucket-level ingestion asks Bedrock to read every project's data in the domain,
    which the project role is rightly denied ("could not be denied access to s3://<bucket>/"
    naming the bucket root), and which would index other teams' objects if it ever were
    allowed. A demo about governance must not quietly index the whole domain bucket.

    The prefix needs a trailing slash so `.../source/v2/` cannot also match a sibling key
    like `.../source/v20`.
    -----------------------------------------------------------------------------------
    """
    governed_prefix = cfg.governed_prefix(config.DATA_VERSION_AFTER).strip("/")
    return {
        "type": "MANAGED_KNOWLEDGE_BASE_CONNECTOR",
        "managedKnowledgeBaseConnectorConfiguration": {
            "connectorParameters": {
                "type": "S3",
                "version": "1",
                "connectionConfiguration": {
                    "bucketName": cfg.bucket,
                    # REQUIRED by the managed S3 connector (confirmed via failureReasons).
                    "bucketOwnerAccountId": bucket_owner_account_id,
                },
                # Ingest ONLY the governed v2 bytes notebook 04 published, never the rest
                # of a shared bucket.
                "filterConfiguration": {
                    "inclusionPrefixes": [f"{governed_prefix}/"],
                },
            }
        },
    }


def _wait_data_source_available(agent, kb_id: str, ds_id: str, *, timeout_s: float = 120.0,
                                poll_s: float = 5.0) -> tuple[str, list[str]]:
    """Bounded-poll a managed-KB data source until it leaves CREATING.

    Returns `(status, failure_reasons)`. CreateDataSource for a managed KB is async
    (CREATING -> AVAILABLE), mirroring the KB create. This uses the same bounded-poll style
    as `_wait_kb_active`: fixed attempts, sleep between polls, a poll error returned as a
    synthetic terminal status string rather than raised, and the last observed status
    returned on timeout. AVAILABLE is success; any status containing "FAIL" is terminal;
    CREATING/UPDATING keep the loop going.

    `failure_reasons` is the service's own account of what went wrong, read from
    `dataSource.failureReasons`. It is the ONLY field that says WHY a source failed, and
    the caller reports it instead of letting the next call fail with a generic
    ConflictException. This is the same field that established the connector's required
    `bucketOwnerAccountId` (see `_managed_s3_data_source_config`); dropping it on the floor
    is what made this path undiagnosable. Empty for a healthy source.

    Reads `get_data_source(knowledgeBaseId=..., dataSourceId=...) ->
    {"dataSource": {"status": ..., "failureReasons": [...]}}`.
    """
    tries = max(1, int(timeout_s / poll_s))
    last = "UNKNOWN"
    for i in range(tries):
        try:
            resp = agent.get_data_source(knowledgeBaseId=kb_id, dataSourceId=ds_id)
        except Exception as exc:  # noqa: BLE001  poll error recorded as data, not raised
            return f"poll error: {type(exc).__name__}: {exc}"[:160], []
        ds = resp.get("dataSource") or {}
        last = ds.get("status") or "UNKNOWN"
        reasons = [str(r) for r in (ds.get("failureReasons") or [])]
        if last == "AVAILABLE":
            return last, reasons
        if "FAIL" in last:  # FAILED / DELETE_UNSUCCESSFUL -> terminal, stop waiting
            return last, reasons
        if i < tries - 1:
            time.sleep(poll_s)
    return f"timeout after {timeout_s:g}s (last status: {last})", []


def setup_chat_kb(products_v2: dict[str, dict], *, gp=None) -> BackendStatus:
    """Create a managed knowledge base over the v2 governed S3 data and start ingestion (Req 1.1).

    Gated by `config.AWS.build_kb` (env `DEMO_BUILD_KB`, default off), matching the
    `DEMO_LAUNCH_TRAINING` / `DEMO_RUN_BATCH` convention.

    Guard OFF (the default): return `_guard_off_plan` naming the `create_knowledge_base`
    (MANAGED) + `create_data_source` (MANAGED_KNOWLEDGE_BASE_CONNECTOR / S3) +
    `start_ingestion_job` calls and the document count (`len(products_v2)`), creating
    nothing (Req 1.4, 6.1, 6.2). The notebook prints this plan and falls back to
    `bedrock.chat_answer`.

    Guard ON: lazily use the `bedrock-agent` client to create (or reuse by
    `config.AWS.kb_name` if a KB with that name already exists) the AgentCore MANAGED
    knowledge base, wait for it to reach ACTIVE, create a MANAGED_KNOWLEDGE_BASE_CONNECTOR
    S3 data source over the demo bucket (the governed v2 bytes from notebook 04), then
    START an async ingestion job (`start_ingestion_job`) to index that S3 data. Ingestion
    is NOT blocked on: the data source is bounded-polled to AVAILABLE (best effort), then
    `available=True` is returned once ingestion has started, with a note that indexing is
    async. Return `handle={"knowledge_base_id", "data_source_id", "ingestion_job_id"}`.

    On any exception, return `BackendStatus(available=False, reason=...)` with the failure
    recorded as data (never `except Exception: pass`, per the style rule); the notebook
    prints the reason and falls back (Req 1.5).
    """
    cfg = config.AWS
    plan = {
        "backend": "Amazon Bedrock AgentCore managed knowledge base",
        "kb_name": cfg.kb_name,
        "calls": ["bedrock-agent.create_knowledge_base (MANAGED / AgentCore)",
                  "bedrock-agent.create_data_source "
                  "(MANAGED_KNOWLEDGE_BASE_CONNECTOR / S3)",
                  "bedrock-agent.start_ingestion_job (async S3 index)"],
        "documents": len(products_v2),
        "governed_prefix": cfg.governed_prefix(config.DATA_VERSION_AFTER),
        "guard": {"DEMO_BUILD_KB": cfg.build_kb},
    }
    if not cfg.build_kb:
        return _guard_off_plan("chat", plan, "DEMO_BUILD_KB")

    # Guard on: the managed KB create needs a role BEDROCK can assume, which is not the
    # SageMaker execution role (different trust policy). config.resolve_kb_role() takes the
    # DEMO_KB_ROLE_ARN override, else the SMUS project role, and never falls back to the
    # caller's own identity. Short-circuit with a clear reason rather than let
    # create_knowledge_base raise a raw boto3 ValidationException.
    role = config.resolve_kb_role()
    if not role:
        return BackendStatus(
            name="chat", available=False,
            reason=("no knowledge base role resolved: set DEMO_KB_ROLE_ARN to a role that "
                    "trusts bedrock.amazonaws.com and can read the governed S3 prefix, or "
                    "run inside SMUS where the project role is auto-detected"),
            plan=plan)

    # Refuse a role that no service principal can ever assume BEFORE creating anything.
    # Without this the run creates a knowledge base and a data source, the data source
    # fails with "could not be assumed", and both are left behind on every attempt.
    hopeless = config.unassumable_by_service_reason(role)
    if hopeless:
        return BackendStatus(
            name="chat", available=False,
            reason=(f"the resolved knowledge base role cannot be used because {hopeless}: "
                    f"{role}. Set DEMO_KB_ROLE_ARN to a role whose trust policy allows "
                    f"bedrock.amazonaws.com (see RUNBOOK). Nothing was created.")[:600],
            plan=plan)

    # Guard on: create/reuse the KB, create the managed S3 connector data source, and start
    # the async ingestion job.
    try:
        agent = config.aws_client("bedrock-agent")  # lazy: no boto3 in local mode

        # Reuse an existing KB with the configured name if present, else create one.
        kb_id = _find_kb_by_name(agent, cfg.kb_name)
        if kb_id is None:
            # ---------------------------------------------------------------
            # DESIGN-TIME: single boto3-version-sensitive keyword block for the KB create.
            # Selects the fully service-managed (AgentCore) MANAGED variant -- no customer
            # vector store to provision. Confirmed against the installed model:
            # KnowledgeBaseType includes "MANAGED". If a boto3 version renames or
            # restructures these keys, this is the only edit needed.
            create_kb_kwargs = {
                "name": cfg.kb_name,
                "roleArn": role,
                "knowledgeBaseConfiguration": {"type": "MANAGED"},
            }
            # ---------------------------------------------------------------
            created = agent.create_knowledge_base(**create_kb_kwargs)
            kb_id = created["knowledgeBase"]["knowledgeBaseId"]

        # A managed KB stays CREATING for a while after create returns; create_data_source
        # against a non-ACTIVE KB raises ConflictException. Wait for ACTIVE first. A reused
        # KB is presumably already ACTIVE, but the poll is cheap and confirms it.
        kb_status = _wait_kb_active(agent, kb_id)
        if kb_status != "ACTIVE":
            return BackendStatus(
                name="chat", available=False,
                reason=f"knowledge base {kb_id} did not reach ACTIVE: {kb_status}"[:200],
                plan=plan)

        # MANAGED_KNOWLEDGE_BASE_CONNECTOR / S3 data source over the governed v2 bytes.
        # The connector config (and the prefix-scoping uncertainty) is isolated in
        # _managed_s3_data_source_config's DESIGN-TIME block.
        owner_acct = _bucket_owner_account_id(cfg)
        if not owner_acct:
            return BackendStatus(
                name="chat", available=False,
                reason=("could not resolve the S3 bucket owner account id (required by the "
                        "managed S3 connector); set credentials or a 12-digit account "
                        "suffix on DEMO_BUCKET"),
                plan=plan, handle={"knowledge_base_id": kb_id})
        # Idempotent create_data_source. create_data_source raises ConflictException if a
        # data source with the base name already exists on the KB. Three cases:
        #   1. A REUSABLE (non-deleting) data source with the base name exists -> reuse it.
        #   2. No data source with the base name exists -> create it with the base name.
        #   3. The base name is occupied by a DELETING/DELETE_FAILED data source from a
        #      prior teardown (managed-KB deletes are slow and do not free the name until
        #      they complete) -> a re-run must not block for minutes or fail. Create with a
        #      unique run-suffixed name so deployment proceeds immediately. Reuse-by-name on
        #      the base name resumes once the stale delete finishes.
        base_ds_name = f"{cfg.kb_name}-s3"
        existing_id, existing_status = _find_data_source_by_name(agent, kb_id, base_ds_name)
        if existing_id is not None and existing_status not in _DS_UNUSABLE_STATUSES:
            ds_id = existing_id  # case 1: reuse
        else:
            # case 2 (name free) or case 3 (base name stuck deleting): pick a create name.
            ds_name = base_ds_name
            if existing_id is not None:  # base name occupied by a delete in flight
                ds_name = f"{base_ds_name}-{int(time.time())}"
            ds = agent.create_data_source(
                knowledgeBaseId=kb_id,
                name=ds_name,
                dataSourceConfiguration=_managed_s3_data_source_config(cfg, owner_acct),
            )
            ds_id = ds["dataSource"]["dataSourceId"]

        # CreateDataSource is async (CREATING -> AVAILABLE). Bounded-poll to AVAILABLE, but
        # do not hard-fail if it is still CREATING: start_ingestion_job queues the index and
        # the service processes it once the source is ready. Record the observed status.
        ds_status, ds_failures = _wait_data_source_available(agent, kb_id, ds_id)

        # A source that reached a terminal FAIL state will NEVER ingest: start_ingestion_job
        # answers "ConflictException: You cannot start a ... " for it. Calling it anyway
        # buried the real problem behind a second, generic error and truncated the service's
        # own explanation out of the message. Stop here and report failureReasons, which is
        # the only text that says what to actually fix.
        if "FAIL" in ds_status:
            detail = "; ".join(ds_failures) if ds_failures else "no failureReasons reported"
            return BackendStatus(
                name="chat", available=False,
                reason=(f"data source {ds_id} is {ds_status}, so ingestion cannot start. "
                        f"Service failureReasons: {detail}")[:600],
                plan=plan,
                handle={"knowledge_base_id": kb_id, "data_source_id": ds_id,
                        "data_source_status": ds_status,
                        "data_source_failure_reasons": ds_failures})

        # Start the async ingestion job that indexes the S3 data. Confirmed present in the
        # installed model (StartIngestionJob: knowledgeBaseId + dataSourceId). Do NOT block
        # on full ingestion; record the job id and note that indexing is async.
        ingestion_job_id = None
        try:
            job = agent.start_ingestion_job(knowledgeBaseId=kb_id, dataSourceId=ds_id)
            ingestion_job_id = (job.get("ingestionJob") or {}).get("ingestionJobId")
        except Exception as exc:  # noqa: BLE001  degrade gracefully; reason recorded as data
            extra = f" failureReasons: {'; '.join(ds_failures)}" if ds_failures else ""
            return BackendStatus(
                name="chat", available=False,
                reason=(f"data source {ds_id} created (status {ds_status}) but "
                        f"start_ingestion_job failed: {type(exc).__name__}: {exc}."
                        f"{extra}")[:600],
                plan=plan,
                handle={"knowledge_base_id": kb_id, "data_source_id": ds_id,
                        "data_source_status": ds_status})

        return BackendStatus(
            name="chat", available=True, plan=plan,
            reason=(f"ingestion started (job {ingestion_job_id}); indexing is async, so "
                    f"retrieval sharpens as it completes (data source: {ds_status})")[:200],
            handle={"knowledge_base_id": kb_id, "data_source_id": ds_id,
                    "ingestion_job_id": ingestion_job_id})
    except Exception as exc:  # noqa: BLE001  reason recorded as data, never swallowed silently
        return BackendStatus(
            name="chat", available=False,
            reason=f"{type(exc).__name__}: {exc}"[:200], plan=plan)


def _find_kb_by_name(agent, kb_name: str) -> str | None:
    """Return the id of an existing managed KB with `kb_name`, or None if none is found.

    Reuse-by-name keeps a re-run from creating a duplicate KB, mirroring the reuse-by-name
    behaviour elsewhere in the demo. A discovery failure is treated as "not found" so the
    caller creates a fresh KB rather than crashing.
    """
    try:
        paginator = agent.get_paginator("list_knowledge_bases")
        pages = paginator.paginate()
    except Exception:  # noqa: BLE001  no paginator available -> single list call
        try:
            pages = [agent.list_knowledge_bases()]
        except Exception:  # noqa: BLE001  cannot list -> treat as not found
            return None
    try:
        for page in pages:
            for summary in page.get("knowledgeBaseSummaries", []):
                if summary.get("name") == kb_name:
                    return summary.get("knowledgeBaseId")
    except Exception:  # noqa: BLE001  cannot enumerate -> treat as not found
        return None
    return None


# A data source in one of these states cannot be reused. Two groups:
#
#   * The delete states do not free the name until the delete completes, so the caller
#     creates under a run-suffixed name rather than waiting minutes.
#   * FAILED is terminal and unrecoverable: ingestion cannot start from it
#     (`start_ingestion_job` answers ConflictException), and nothing about re-running
#     changes its state. Reusing one is an infinite loop -- find the failed source by
#     name, reuse it, conflict on ingestion, repeat -- so a failed source is abandoned and
#     a fresh one created instead. The service returns FAILED even though it is absent
#     from the DataSourceStatus enum in the installed model, which is why this matches on
#     the "FAIL" substring at the call site rather than trusting the enum.
#
# A reusable data source is anything else (AVAILABLE, CREATING, or a transient
# non-delete state).
_DS_UNUSABLE_STATUSES = {"DELETING", "DELETE_FAILED", "DELETE_UNSUCCESSFUL", "FAILED"}


def _find_data_source_by_name(agent, kb_id: str, ds_name: str):
    """Return (data_source_id, status) for a data source named `ds_name` on `kb_id`.

    Returns (None, None) if no data source with that name exists. Returns the id and status
    even for a DELETING/DELETE_FAILED one, so the caller can distinguish "reusable" from
    "the name is occupied by a delete in flight" (which must be waited out before create,
    not reused). Mirrors `_find_kb_by_name`; a discovery failure is treated as not found.
    """
    try:
        paginator = agent.get_paginator("list_data_sources")
        pages = paginator.paginate(knowledgeBaseId=kb_id)
    except Exception:  # noqa: BLE001  no paginator available -> single list call
        try:
            pages = [agent.list_data_sources(knowledgeBaseId=kb_id)]
        except Exception:  # noqa: BLE001  cannot list -> treat as not found
            return None, None
    try:
        for page in pages:
            for summary in page.get("dataSourceSummaries", []):
                if summary.get("name") == ds_name:
                    return summary.get("dataSourceId"), summary.get("status")
    except Exception:  # noqa: BLE001  cannot enumerate -> treat as not found
        return None, None
    return None, None


def _retrieve(kb_id: str, query_text: str, *, n_results: int = 20) -> dict:
    """One `retrieve` against a managed knowledge base.

    Factored out so the readiness probe in `wait_for_kb_ready` queries the index exactly
    the way the graded path does. Two copies of this call would drift, and a probe that
    asked an easier question than the real query would declare the index ready while the
    pass still missed.

    The governed prefix holds support_tickets.jsonl (1.1 MB) alongside
    product_descriptions.jsonl (370 KB), so ticket chunks routinely outrank the product
    record -- measured 4 of the top 5 for one product. Asking for more results is what
    gives `_governed_record_from_results` a chance to find it.

    MANAGED knowledge bases take `managedSearchConfiguration`; passing
    `vectorSearchConfiguration` (the shape every self-managed example uses) fails with
    "Incompatible configuration: vectorSearchConfiguration is not supported for managed
    knowledge bases".
    """
    runtime = config.aws_client("bedrock-agent-runtime")  # lazy: no boto3 in local mode
    return runtime.retrieve(
        knowledgeBaseId=kb_id,
        retrievalQuery={"text": query_text},
        retrievalConfiguration={"managedSearchConfiguration": {"numberOfResults": n_results}},
    )


def wait_for_kb_ready(status: BackendStatus, products_v2: dict[str, dict], *,
                      tries: int = 20, delay: float = 6.0) -> dict:
    """Block until the index can return a known product's governed record.

    An ingestion job reporting COMPLETE does not mean the vector index can answer yet.
    Measured on a first run in a fresh namespace: the job completed at 05:50:27, the
    governed pass began at 05:52:00, and the first four queries came back with 0, 0, 4
    and 3 passages, none containing the product asked about. Every query from 05:52:12
    onward returned 16 to 20 and parsed cleanly. Chat accuracy was recorded as 50% and
    the board said `regressed` next to it, in the one column the demo argues improves
    things.

    So readiness is defined as the thing the pass depends on: a `retrieve` for a known
    product whose results contain that product's governed record, checked with the same
    `_governed_record_from_results` the graded path uses. Nothing is captured and no
    answer is graded here.

    Returns the outcome as data -- never raises, never prints -- so the notebook can
    report it and continue. `ready=False` after the timeout means the pass will record
    misses, which is the correct outcome for an index that cannot answer, and the reason
    says it was readiness rather than accuracy.
    """
    out: dict[str, Any] = {"ready": False, "attempts": 0, "waited_s": 0.0,
                           "probe_product": "", "reason": ""}
    kb_id = (status.handle or {}).get("knowledge_base_id", "")
    if not status.available or not kb_id:
        out["reason"] = "no knowledge base to probe; chat falls back to Converse"
        return out
    if not products_v2:
        out["reason"] = "no products to probe with"
        return out
    # Deterministic, so two runs probe the same product and a failure is reproducible.
    probe = min(products_v2)
    out["probe_product"] = probe
    for attempt in range(1, tries + 1):
        out["attempts"] = attempt
        try:
            resp = _retrieve(kb_id, f"Can I return this item? product {probe}")
            record, _uri = _governed_record_from_results(resp, probe)
        except Exception as exc:  # noqa: BLE001  reason as data; caller decides
            out["reason"] = f"{type(exc).__name__}: {exc}"[:200]
            record = None
        if record is not None:
            out["ready"] = True
            out["reason"] = (f"retrieval returned the governed record for {probe} "
                             f"on attempt {attempt}")
            return out
        if attempt < tries:
            time.sleep(delay)
            out["waited_s"] = round(out["waited_s"] + delay, 1)
    if not out["reason"]:
        out["reason"] = (f"retrieval never returned the governed record for {probe} after "
                         f"{tries} attempts over {out['waited_s']:.0f}s; chat answers will "
                         f"be recorded as misses, which is an index-readiness result and "
                         f"not an accuracy one")
    return out


def chat_answer_kb(product_id: str, question: str, status: BackendStatus,
                   *, gp=None) -> tuple[dict, consumers.Usage]:
    """Answer the return-eligibility question by querying the managed knowledge base.

    Queries `bedrock-agent-runtime.retrieve(knowledgeBaseId=..., retrievalQuery={"text":
    ...})` -- retrieve ONLY, not `retrieve_and_generate`, no agent (Req 1.2, 1.3) -- pulls
    the product's current passage text, and reads the verdict with `bedrock._extract_bool`.

    The answer dict matches `bedrock.chat_answer` EXACTLY in keys:
    `{"product_id", "return_class", "refund_eligible": bool|None, "answer_how", "message",
    "source_version": "v2"}`.

    return_class decision: `retrieve` returns passage text, not a structured record, so the
    class is not directly available. It is parsed from the retrieved passage (the ingested
    document carries a `return_class: <class>` line) when present, else left `""` -- never
    fabricated. A retrieval with no readable verdict sets `refund_eligible=None` with
    `HOW_UNDETERMINED` -- a Miss (Req 7.1, 7.3).

    Usage: `retrieve` reports no token usage, so it is approximated (labelled illustrative)
    via `consumers.est_tokens` on the question plus the retrieved passage text, mirroring
    how `bedrock.chat_answer` builds Usage as closely as the no-token-usage case allows.
    """
    kb_id = status.handle["knowledge_base_id"]
    # Named, because the usage below prices exactly this string: the query is the only
    # text a model was given on this path. Factoring the retrieve out dropped the
    # variable and left that calculation referring to a name that no longer existed.
    query_text = f"{question} product {product_id}"
    resp = _retrieve(kb_id, query_text)

    passage = _passage_text(resp)
    record, source_uri = _governed_record_from_results(resp, product_id)

    if record is None:
        # Retrieval did not return this product's governed record. That is an UNANSWERED
        # question, and it is scored as a miss. The alternative -- guessing from whatever
        # text came back -- is what produced a constant False before.
        return_class = ""
        verdict, how = None, bedrock.HOW_UNDETERMINED
    else:
        # The class comes from the record RETRIEVAL RETURNED, and eligibility follows the
        # policy rule the prompt itself states (only standard_30d is refundable).
        #
        # Read bedrock._extract_bool's docstring before touching this. It forbids a
        # `default` parameter because callers used to pass
        # `product["return_class"] == "standard_30d"` taken from THEIR OWN SNAPSHOT, which
        # is how source._gold_for_ticket computes the gold answer -- so an unreadable
        # response scored as correct and the backend contributed nothing. The difference
        # here is the source of the class: this one is what the knowledge base returned, so
        # a stale or wrong-product record yields a WRONG answer and is scored as one. Never
        # substitute the caller's product dict for the retrieved record.
        return_class = str(record.get("return_class") or "")
        verdict = return_class == config.REFUNDABLE_CLASS
        how = bedrock.HOW_JSON  # parsed from the governed record's own JSON

    # The key set is a CONTRACT: run_pass uses chat_answer_kb and bedrock.chat_answer
    # interchangeably, and test_chat_miss pins it. `source_uri` deliberately does not go in
    # here -- the capture artifact already records the governed source for the slide, and
    # widening this dict for one backend would break the swap.
    answer = {
        "product_id": product_id,
        "return_class": return_class,
        "refund_eligible": verdict,
        "answer_how": how,
        "message": bedrock.summary_line(passage),
        "source_version": "v2",
    }
    # Usage for a path that performs NO model inference.
    #
    # This used to report `context_tokens = est_tokens(passage)`, the whole retrieved
    # blob. That made governed chat read $124.64/day against the Converse path's $6.29, a
    # 20x regression in the one beat whose claim is lower cost. The figure was an
    # artifact, not a saving that vanished.
    #
    # The error is in KIND, not magnitude. This path calls `retrieve` and nothing else:
    # no retrieve_and_generate, no converse. The verdict comes from
    # `_governed_record_from_results` parsing the governed JSON locally. So no model ever
    # read those passages, and pricing them at model INPUT rates charges inference that
    # did not happen. Retrieved text is a response, not a prompt. Measured on the live
    # run: 18.9 passages per query, which is how an estimate from text length reached 20x.
    #
    # What a model was actually given is the query. The knowledge base's own retrieval
    # charge is real but is billed per query, not per token, so it is outside this
    # token-based cost model -- `record_metrics` says so on the chat cost row rather than
    # letting a near-zero number imply the retrieval was free.
    usage = consumers.Usage(
        system_tokens=0,
        context_tokens=0,
        input_tokens=consumers.est_tokens(query_text),
        output_tokens=0,
    )

    # Demo artifact (slide 15): the governed source(s) the managed KB cited for this
    # answer, read from the retrieve response's result locations (the S3 URI carries
    # the /v2/ governed-version marker). Best-effort for DISPLAY only -- a capture
    # error is recorded as data, never raised, so the graded answer above is unaffected.
    try:
        citations = demo_capture.citations_from_retrieve(resp)
        demo_capture.capture_catalog_citation(product_id, question, answer, citations)
    except Exception as exc:  # noqa: BLE001  display-only; reason recorded as data
        demo_capture.capture_catalog_citation(
            product_id, question, answer, [],
            capture_error=f"{type(exc).__name__}: {exc}"[:200])
    return answer, usage


def _passage_text(resp: dict) -> str:
    """Join the text of the retrieved passages from a `retrieve` response.

    Each `retrievalResults` entry carries `content.text`. Missing/empty results yield an
    empty string, which the verdict parser reads as undetermined (a Miss), never a guess.

    Kept for display (the `message` field and the capture artifact). It must NOT be used to
    decide the verdict: see `_governed_record_from_results` for why blending every chunk
    into one blob and pattern-matching it produced a constant wrong answer.
    """
    parts = []
    for result in resp.get("retrievalResults", []) or []:
        text = (result.get("content") or {}).get("text")
        if text:
            parts.append(text)
    return "\n".join(parts)


def _governed_record_from_results(resp: dict, product_id: str) -> tuple[dict | None, str]:
    """Find the governed JSON record for `product_id` among the retrieved chunks.

    Returns `(record, source_uri)`, or `(None, "")` when retrieval did not bring the
    product's record back -- which the caller must treat as an unanswered question, not as
    a guess.

    WHY THIS EXISTS. The ingested documents are the governed JSONL files, one JSON object
    per line:

        {"product_id": "P-10000", ..., "return_class": "hazmat_no_ship", ...}

    The previous code concatenated EVERY retrieved chunk -- product records, support-ticket
    transcripts, policy text -- into one string and pattern-matched that. Two failures
    compounded:

      * `_return_class_from_passage` looked for a line starting `return_class:`, a format
        nothing ingested here actually has (it is `"return_class":` inside JSON), so the
        class read as "" for every product;
      * `bedrock._extract_bool` then found no single parseable JSON object in the blended
        blob, matched a strong negative in some ticket transcript, and returned False by
        heuristic.

    So chat answered "not refundable" for every product, and scored whatever share of the
    sample happened to be non-refundable. That is an accuracy number with no model or
    retrieval contribution in it at all.

    Selecting one record by product_id fixes both: the verdict comes from the governed
    record RETRIEVAL ACTUALLY RETURNED, and a retrieval that misses the product is a miss.
    `demos/demo_catalog.py` already did this; the library did not.
    """
    import json  # local, matching this module's "nothing heavy at import" convention

    # Scan each chunk for JSON objects with raw_decode rather than parsing line by line.
    # The ingested file is JSONL, but the chunker does NOT preserve its line structure: a
    # retrieved chunk routinely carries several records glued together with no newline
    # between them, so json.loads on the "line" fails with
    #     Extra data: line 1 column 297 (char 296)
    # and a line-based reader discards a chunk that does contain the record. That was
    # measured: the product's chunk was retrieved, and rejected, for 4 of 15 probes.
    # raw_decode consumes one object at a time and reports where it ended, so successive
    # objects are read, and a truncated one at a chunk boundary just ends the scan.
    decoder = json.JSONDecoder()
    for result in resp.get("retrievalResults", []) or []:
        text = (result.get("content") or {}).get("text") or ""
        uri = ((result.get("location") or {}).get("s3Location") or {}).get("uri", "")
        pos = 0
        while True:
            start = text.find("{", pos)
            if start < 0:
                break
            try:
                obj, end = decoder.raw_decode(text, start)
            except ValueError:
                pos = start + 1  # not the start of a valid object; keep looking
                continue
            if (isinstance(obj, dict) and obj.get("product_id") == product_id
                    and "return_class" in obj):
                return obj, uri
            pos = max(end, start + 1)
    return None, ""


def _return_class_from_passage(passage: str) -> str:
    """Read `return_class: <class>` off a retrieved passage, or "" if absent.

    The ingested document (see `_kb_document`) states the class on its own line, so the
    passage carries it back. Never fabricated: an absent line yields "".
    """
    for line in passage.splitlines():
        stripped = line.strip()
        if stripped.lower().startswith("return_class:"):
            return stripped.split(":", 1)[1].strip()
    return ""


def teardown_chat_kb(handle: dict, *, dry_run: bool = True, gp=None) -> dict:
    """Delete the data source then the knowledge base, in dependency order (Req 6.3).

    Dry-run by default (production-safety), matching `aws.cleanup`: it lists what WOULD be
    deleted and changes nothing. With `dry_run=False` it deletes the CUSTOM data source
    first, then the managed KB (the KB owns the data source, so order matters). Individual
    failures are recorded as data, not raised.
    """
    kb_id = handle.get("knowledge_base_id")
    ds_id = handle.get("data_source_id")
    actions: list[dict] = []

    def do(kind: str, ident: str | None, fn):
        if not ident:
            return
        if dry_run:
            actions.append({"would_delete": kind, "id": ident})
            return
        try:
            fn()
            actions.append({"deleted": kind, "id": ident})
        except Exception as exc:  # noqa: BLE001  reason recorded as data
            actions.append({"error": kind, "id": ident,
                            "reason": f"{type(exc).__name__}: {exc}"[:160]})

    agent = None
    if not dry_run:
        agent = config.aws_client("bedrock-agent")  # lazy: no boto3 in local mode

    # Data source first (the KB owns it), then the KB.
    do("data_source", ds_id,
       lambda: agent.delete_data_source(knowledgeBaseId=kb_id, dataSourceId=ds_id))
    do("knowledge_base", kb_id,
       lambda: agent.delete_knowledge_base(knowledgeBaseId=kb_id))

    return {"dry_run": dry_run, "actions": actions}


# --------------------------------------------------------------------------
# 2. Triage_App: huggingface-reasoning-qwen3-4b-instruct-2507 on SageMaker AI via JumpStart
# --------------------------------------------------------------------------
#
# The triage model is the user-confirmed Qwen3 instruct model
# `huggingface-reasoning-qwen3-4b-instruct-2507` at model version "*", deployed on a GPU
# instance through SageMaker JumpStart with the v2 `JumpStartModel` API and invoked as a
# real-time endpoint. It is used text-only here, which is fine for a constrained
# ticket-classification task that returns strict JSON.
#
# Setup precedence (design "2. Triage_App"):
#   1. reuse:     config.AWS.qwen_endpoint_name set -> available=True, invoke that endpoint
#                 by name, deploy NOTHING (Req 2.2). Wins regardless of the deploy guard.
#   2. guard off: config.AWS.deploy_triage off -> _guard_off_plan naming the ModelBuilder /
#                 from_jumpstart_config / Compute / build / deploy calls, deploy nothing
#                 (Req 2.4, 6.1, 6.2).
#   3. guard on:  lazily import the SageMaker SDK and deploy via ModelBuilder (create path),
#                 requiring sm_execution_role_arn (Req 2.1, 2.5).
#
# Honesty rule (Req 7.1): Qwen3 are reasoning models that emit `<think>` traces by default,
# so the triage prompt appends the `/no_think` command (documented in the AWS blog) to get a
# direct answer with no reasoning text. Any residual reasoning text or otherwise unparseable
# output stays unparseable and grades a miss in `aws_run._grade_queue` -- never gold-derived.


# JumpStart tags every endpoint it deploys with the model id it served, which is what makes
# discovery reliable rather than a name-prefix guess. Read off a live endpoint:
#     sagemaker-sdk:jumpstart-model-id -> huggingface-reasoning-qwen3-4b-instruct-2507
_JUMPSTART_MODEL_ID_TAG = "sagemaker-sdk:jumpstart-model-id"

# How many InService endpoints to examine. Each costs one list_tags call, so an account
# with hundreds of endpoints must not turn discovery into a scan. Hitting the cap is
# reported as the reason, never passed off as "nothing found".
_DISCOVER_LIMIT = 50


def _recorded_triage_endpoint() -> tuple[str, str]:
    """The endpoint name a previous run of this demo recorded. Returns `(name, reason)`.

    Used only to decide OWNERSHIP. An endpoint named in our own receipt was created by an
    earlier run of this demo, so notebook 99 should still delete it. Anything else
    discovery turns up is treated as somebody else's and marked `reused=True`, because
    deleting an endpoint the demo did not create is not ours to do.
    """
    import json

    path = config.apps_state_path()
    if not path.is_file():
        return "", f"no receipt at {path.name}"
    try:
        receipt = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        return "", f"receipt unreadable: {type(exc).__name__}: {exc}"[:160]
    recorded = ((receipt.get("triage_endpoint") or {}).get("endpoint_name") or "")
    return str(recorded), "" if recorded else f"{path.name} records no triage endpoint"


def _discover_triage_endpoint() -> tuple[dict, str]:
    """Find an InService endpoint already serving this JumpStart model id.

    Returns `(handle, reason)`. The handle is empty when nothing usable was found, and the
    reason always says why, so a run that went on to deploy can explain itself.

    This exists because the reuse path keyed only on `DEMO_QWEN_ENDPOINT_NAME`, and
    JumpStart names the endpoints it creates after the model plus a timestamp. With that
    variable unset, every run of notebook 05 deployed a FRESH `ml.g4dn.12xlarge`, and
    because the receipt holds one triage endpoint per namespace, run N+1 overwrote run N's
    name and left run N's endpoint running with nothing recording its id. Observed twice
    in one evening, 1h40m apart.

    Makes AWS calls, so it is skipped unless `config.MODE` is aws. Creates nothing, which
    is why it runs before the deploy guard rather than after it: finding an endpoint that
    already exists is not a cost decision.
    """
    cfg = config.AWS
    if config.MODE != "aws":
        return {}, f"discovery skipped in mode {config.MODE}"

    try:
        sm = config.aws_client("sagemaker")
    except Exception as exc:  # noqa: BLE001  reason as data; caller falls through
        return {}, f"could not create a sagemaker client: {type(exc).__name__}: {exc}"[:160]

    recorded, recorded_reason = _recorded_triage_endpoint()

    try:
        examined, candidates = 0, []
        paginator = sm.get_paginator("list_endpoints")
        for page in paginator.paginate(StatusEquals="InService",
                                       SortBy="CreationTime", SortOrder="Descending"):
            for ep in page.get("Endpoints") or []:
                if examined >= _DISCOVER_LIMIT:
                    break
                examined += 1
                name, arn = ep.get("EndpointName", ""), ep.get("EndpointArn", "")
                if not (name and arn):
                    continue
                tags = {t["Key"]: t["Value"] for t in
                        sm.list_tags(ResourceArn=arn).get("Tags") or []}
                if tags.get(_JUMPSTART_MODEL_ID_TAG) == cfg.qwen_model_id:
                    candidates.append(name)
            if examined >= _DISCOVER_LIMIT:
                break
    except Exception as exc:  # noqa: BLE001  reason as data; caller falls through
        return {}, f"discovery failed: {type(exc).__name__}: {exc}"[:160]

    if not candidates:
        tail = (f"; examined the {_DISCOVER_LIMIT}-endpoint cap, so one may exist further "
                f"down the list" if examined >= _DISCOVER_LIMIT else "")
        return {}, (f"no InService endpoint is tagged {_JUMPSTART_MODEL_ID_TAG}="
                    f"{cfg.qwen_model_id} ({examined} examined){tail}")

    # Prefer the one our own receipt names: that one this demo created, so teardown may
    # delete it. Otherwise take the newest and leave it alone at teardown.
    ours = recorded if recorded in candidates else ""
    name = ours or candidates[0]

    # Record the model name while we are here. Not fatal if it fails:
    # teardown_triage_endpoint reads it back off the endpoint config when the handle has
    # none, which is the path that rescues older receipts.
    model_name = ""
    try:
        cfg_name = sm.describe_endpoint(EndpointName=name).get("EndpointConfigName", "")
        if cfg_name:
            variants = sm.describe_endpoint_config(
                EndpointConfigName=cfg_name).get("ProductionVariants") or []
            model_name = next((v["ModelName"] for v in variants if v.get("ModelName")), "")
    except Exception:  # noqa: BLE001  teardown re-resolves it; absence is handled there
        model_name = ""

    extra = "" if ours else f" (not in our receipt: {recorded_reason or 'different name'})"
    return (
        {"endpoint_name": name, "model_name": model_name,
         # `reused` is the teardown switch: teardown_triage_endpoint never deletes a
         # reused endpoint. False only when our own receipt names it, because then an
         # earlier run of THIS demo created it and leaving it running is the leak.
         "reused": not bool(ours),
         "discovered": True},
        f"reusing the InService endpoint {name}"
        + (" recorded by an earlier run of this demo" if ours else extra)
        + f"; deployed nothing. {len(candidates)} candidate(s) matched.",
    )


def _triage_deploy_plan() -> dict:
    """The exact JumpStartModel deploy plan, shared by the guard-off status and the guard-on
    branch so the printed plan and the executed call cannot drift apart.

    Names the v2 SageMaker SDK path -- `JumpStartModel(model_id, model_version,
    instance_type, role)` + `model.deploy(accept_eula=True)` -- and the model id / version /
    instance, mirroring `training.launch_finetune`'s plan shape. (Installed SDK: 2.257.6 /
    v2; the v3-era `ModelBuilder.from_jumpstart_config(JumpStartConfig(...), Compute(...))`
    path does not exist in v2.)
    """
    cfg = config.AWS
    return {
        "backend": "SageMaker JumpStart endpoint (JumpStartModel, v2 SDK)",
        "model_id": cfg.qwen_model_id,
        "model_version": cfg.qwen_model_version,
        "instance_type": cfg.qwen_instance,
        "calls": [
            "JumpStartModel(model_id, model_version, instance_type, role)",
            "model.deploy(accept_eula=True)",
        ],
        "role_arn": cfg.sm_execution_role_arn or "<DEMO_SM_EXEC_ROLE unset>",
        "guard": {"DEMO_DEPLOY_TRIAGE": cfg.deploy_triage},
    }


def setup_triage_endpoint(*, src=None) -> BackendStatus:
    """Deploy (or reuse) a huggingface-reasoning-qwen3-4b-instruct-2507 JumpStart endpoint. Mirrors training.py.

    Precedence (see the section comment above):

      1. Reuse (Req 2.2): if `config.AWS.qwen_endpoint_name` is set (non-empty), return
         `available=True` with `handle={"endpoint_name": ..., "reused": True}` and deploy
         NOTHING. This wins regardless of the deploy guard, because invoking a pre-existing
         endpoint by name uses a Predictor / sagemaker-runtime invoke, not a JumpStartModel
         deploy (deploy is the create path).

      2. Guard off (Req 2.4, 6.1, 6.2): `config.AWS.deploy_triage` off -> `_guard_off_plan`
         naming the JumpStartModel deploy calls and the model id/version/instance, deploy
         nothing.

      3. Guard on (Req 2.1, 2.5): require `sm_execution_role_arn` like `training.py`; absence
         -> `available=False` with that reason. Otherwise lazily import the SageMaker SDK and
         deploy via `JumpStartModel`, returning `available=True` with
         `handle={"predictor": ..., "endpoint_name": ..., "reused": False}`. A deploy failure
         returns `available=False` with the reason (never `except Exception: pass`).
    """
    cfg = config.AWS
    plan = _triage_deploy_plan()

    # 1. Reuse an existing endpoint by name. Deploy nothing; this wins over the guard.
    if cfg.qwen_endpoint_name:
        return BackendStatus(
            name="triage", available=True, plan=plan,
            handle={"endpoint_name": cfg.qwen_endpoint_name, "reused": True})

    # 1b. Discover an endpoint already serving this model, and reuse that. Runs before the
    # deploy guard because it creates nothing: an endpoint that already exists is not a
    # cost decision, and re-deploying on top of one is how two ml.g4dn.12xlarge ended up
    # billing at once. Skipped outside aws mode (it makes AWS calls); any failure records
    # its reason and falls through to the behaviour below.
    discovered, discover_reason = _discover_triage_endpoint()
    if discovered:
        return BackendStatus(name="triage", available=True, plan=plan,
                             reason=discover_reason, handle=discovered)

    # 2. Guard off (the default): plan-only, create nothing.
    if not cfg.deploy_triage:
        status = _guard_off_plan("triage", plan, "DEMO_DEPLOY_TRIAGE")
        # Keep the guard's own reason first; append why discovery did not spare the
        # deploy, so a plan-only run says what it looked for.
        status.reason = f"{status.reason}; {discover_reason}" if status.reason else discover_reason
        return status

    # 3. Guard on: deploy via JumpStartModel (the create path). Needs an execution role,
    # resolved from the env override OR the ambient SMUS session (see
    # config.resolve_execution_role) so the user need not paste an ARN inside SMUS.
    role = config.resolve_execution_role()
    if not role:
        return BackendStatus(
            name="triage", available=False,
            reason=("no SageMaker execution role: set DEMO_SM_EXEC_ROLE or run inside SMUS "
                    "where the execution role is auto-detected"),
            plan=plan)
    plan["role_arn"] = role
    # About to create a billable GPU endpoint. Say why reuse did not apply, so the line
    # above the deploy explains the spend rather than leaving it to be discovered on a bill.
    plan["deploying_because"] = discover_reason

    try:
        # ---------------------------------------------------------------
        # DESIGN-TIME: single SDK-version-sensitive import + JumpStartModel deploy block.
        # This is the ONE place to confirm the JumpStart deploy path against the SageMaker
        # SDK installed in SMUS (design "Design decisions to finalize against live AWS",
        # point 2). The installed SDK is 2.257.6 (v2), so the deploy uses the v2
        # `sagemaker.jumpstart.model.JumpStartModel` class -- NOT the v3-era
        # `ModelBuilder.from_jumpstart_config(JumpStartConfig(...), Compute(...))` path,
        # which does not exist in v2. Isolate any rename or restructure to this block. The
        # SDK is imported lazily HERE so `import apps` in local mode never touches SageMaker.
        from sagemaker.jumpstart.model import JumpStartModel  # v2 SDK (installed: 2.257.6)
        import sagemaker

        # Pin the SageMaker session to the DEMO region (config.AWS.region). Without this,
        # JumpStartModel builds its own default session and picks up the AMBIENT boto3
        # region (for example eu-north-1 from ~/.aws/config), which then looks for the
        # model in the wrong region's jumpstart-cache bucket and fails with
        # "Could not access model data at s3://jumpstart-cache-prod-<region>/...".
        sm_session = sagemaker.Session(boto_session=config.aws_session())

        model = JumpStartModel(model_id=cfg.qwen_model_id,
                               model_version=cfg.qwen_model_version,
                               instance_type=cfg.qwen_instance,
                               role=role,
                               region=cfg.region,
                               sagemaker_session=sm_session)
        predictor = model.deploy(accept_eula=True)
        # ---------------------------------------------------------------
        endpoint_name = getattr(predictor, "endpoint_name", "")
        # Record the MODEL name too. JumpStart generates it independently of the endpoint
        # name (they differ in the millisecond field), so teardown cannot derive one from
        # the other -- it previously tried, and left the model behind. Captured here while
        # the objects are in hand; teardown falls back to reading the endpoint config for
        # receipts written before this field existed.
        model_name = (getattr(predictor, "model_name", "")
                      or getattr(model, "name", "")
                      or getattr(model, "model_name", "") or "")
        return BackendStatus(
            name="triage", available=True, plan=plan,
            handle={"predictor": predictor,
                    "endpoint_name": endpoint_name,
                    "model_name": model_name,
                    "reused": False})
    except Exception as exc:  # noqa: BLE001  reason recorded as data, never swallowed silently
        return BackendStatus(
            name="triage", available=False,
            reason=f"{type(exc).__name__}: {exc}"[:200], plan=plan)


# Qwen3 reasoning-model command that suppresses the `<think>` trace, so the endpoint returns
# a direct answer the triage JSON contract can parse (design + AWS blog).
_NO_THINK = "/no_think"


def _triage_prompt(ticket: dict, indexed_product: dict, policy_index: str) -> str:
    """Build the triage prompt for the Qwen endpoint.

    This is the SAME prompt shape `bedrock.triage_classify` sends to Converse (system text +
    the POLICY INDEX / PRODUCT / CUSTOMER CONTEXT / TICKET / "TRIAGE JSON:" user block),
    folded into one string for the JumpStart text-generation contract, with the `/no_think`
    command appended so Qwen3 answers directly with no reasoning trace (Req 7.1).
    """
    user = (f"POLICY INDEX\n{policy_index[:1200]}\n\n"
            f"PRODUCT (as indexed)\n{indexed_product['description']}\n\n"
            f"CUSTOMER CONTEXT\ncustomer_tier={ticket['customer_tier']}; "
            f"repeat_contact_count={ticket['repeat_contact_count']}\n\n"
            f"TICKET\n{ticket['transcript']}\n\nTRIAGE JSON:")
    return f"{consumers.TRIAGE_SYSTEM}\n\n{user}\n\n{_NO_THINK}"


# JSON Schema for the triage contract, enforced by the endpoint via constrained decoding
# (see _triage_response_format). It pins EXACTLY the shape aws_run._grade_queue /
# consumers.parse_strict grade: the three required keys, the queue/priority enums, and the
# policy_citation pattern. additionalProperties False forbids stray keys. Built from
# config.QUEUES / config.PRIORITIES so it can never drift from parse_strict's vocabulary.
def _triage_json_schema() -> dict:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["queue", "priority", "policy_citation"],
        "properties": {
            "queue": {"type": "string", "enum": list(config.QUEUES)},
            "priority": {"type": "string", "enum": list(config.PRIORITIES)},
            # parse_strict enforces this exact citation pattern: PP-YYYY-NN#D.D
            "policy_citation": {"type": "string",
                                "pattern": r"^[A-Z]{2}-\d{4}-\d{2}#\d\.\d$"},
        },
    }


def _triage_response_format() -> dict:
    """The OpenAI `response_format` block that forces schema-valid triage JSON.

    vLLM (the JumpStart serving container for this model) supports OpenAI-style structured
    outputs on its chat endpoint: a `response_format` of type `json_schema` makes the server
    apply constrained decoding, so the generated tokens are forced to satisfy the schema
    (valid queue/priority enum values, a well-formed citation, no extra keys). This is the
    same guarantee Bedrock Nova tool use gets for refund; here it is opted into explicitly
    because the raw JumpStart endpoint does not constrain output by default.
    """
    return {
        "type": "json_schema",
        "json_schema": {"name": "triage_decision", "strict": True,
                        "schema": _triage_json_schema()},
    }


def _invoke_generated_text(status: BackendStatus, prompt: str, *, max_new_tokens: int = 80) -> str:
    """Invoke the endpoint through the handle and return the model's text answer.

    Uses the OpenAI-compatible CHAT contract the JumpStart vLLM container documents for this
    model ({"messages": [...], "max_tokens": ...}), NOT the older text-generation contract
    ({"inputs": ..., "parameters": {...}}). retrieve_all_examples(model_id, model_version)
    confirms the chat shape is the served one. The chat contract is what lets us pass
    `response_format` for constrained decoding (see _triage_response_format).

    Both endpoint paths converge on reading `choices[0].message.content`:

      * create path -- the handle carries a `predictor` object (from JumpStartModel deploy):
        call `predictor.predict(payload)`. The predictor handles serialization and returns
        the parsed response (dict); if it returns raw bytes/str, json-decode it defensively.
      * reuse path -- the handle carries only an `endpoint_name` (no predictor): invoke via
        the `sagemaker-runtime` client's `invoke_endpoint` (no deploy) and read the `Body`.

    _extract_answer_text reads the chat response shape, and falls back to the legacy
    `generated_text` shape if a container ever returns that instead, so a serving change does
    not silently break parsing.
    """
    import json as _json  # local alias; module already imports nothing heavy at top

    payload = {
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_new_tokens,
        "temperature": 0.0,
        # Constrained decoding: force the output to satisfy the triage JSON schema.
        "response_format": _triage_response_format(),
    }

    predictor = status.handle.get("predictor")
    if predictor is not None:
        # Create path: invoke through the JumpStartModel predictor. It serializes the dict
        # and returns the parsed response; be defensive about bytes/str vs list/dict.
        response = predictor.predict(payload)
        if isinstance(response, (bytes, bytearray)):
            response = _json.loads(response.decode("utf-8"))
        elif isinstance(response, str):
            response = _json.loads(response)
    else:
        # Reuse path: invoke the named endpoint via sagemaker-runtime (lazy: no boto3 in
        # local mode). A Predictor(endpoint_name=...) would work equally; the runtime client
        # keeps this dependency-light and mirrors the rest of the module's client usage.
        runtime = config.aws_client("sagemaker-runtime")
        resp = runtime.invoke_endpoint(
            EndpointName=status.handle["endpoint_name"],
            ContentType="application/json",
            Body=_json.dumps(payload))
        response = _json.loads(resp["Body"].read().decode("utf-8"))

    return _extract_answer_text(response)


def _extract_answer_text(response) -> str:
    """Read the model's text answer from a chat response, with a legacy fallback.

    Primary shape (OpenAI chat): `choices[0].message.content`. Legacy fallback (older
    text-generation containers): a list/dict carrying `generated_text`. Returns "" if
    neither shape yields text -- an empty answer is graded a miss (never a fabricated value).
    """
    # OpenAI chat completion shape.
    if isinstance(response, dict):
        choices = response.get("choices")
        if isinstance(choices, list) and choices:
            msg = (choices[0] or {}).get("message") or {}
            content = msg.get("content")
            if isinstance(content, str) and content.strip():
                return content.strip()
    # Legacy text-generation shape: list[{generated_text}] or {generated_text}.
    legacy = response[0] if isinstance(response, list) and response else response
    if isinstance(legacy, dict):
        gen = legacy.get("generated_text")
        if isinstance(gen, str):
            return gen.strip()
    return ""


def triage_classify_qwen(ticket: dict, indexed_product: dict, policy_index: str,
                         status: BackendStatus) -> tuple[str, consumers.Usage]:
    """Classify one ticket by invoking the Qwen3 endpoint as a real-time endpoint (Req 2.3).

    Builds the same prompt shape `bedrock.triage_classify` uses, appends `/no_think`,
    invokes through the endpoint handle (create path via `predictor.predict`, reuse path
    via `sagemaker-runtime.invoke_endpoint`), and normalizes the returned `generated_text`
    through `bedrock._extract_json_object` so it lands in the exact triage JSON contract
    (`queue`, `priority`, `policy_citation`) that `aws_run._grade_queue` /
    `consumers.parse_strict` already grade.

    Any residual reasoning text or otherwise unparseable output stays unparseable -> graded
    a miss (Req 7.1), never a gold-derived value. Returns `(normalized_text, Usage)`, where
    Usage is approximated (labelled illustrative) from prompt and response text lengths via
    `consumers.est_tokens`, mirroring how the Converse triage path builds Usage.
    """
    prompt = _triage_prompt(ticket, indexed_product, policy_index)
    generated_text = _invoke_generated_text(status, prompt)
    # Normalize to the triage contract; unparseable stays unparseable -> a miss.
    text = bedrock._extract_json_object(generated_text)
    # Illustrative usage: the JumpStart response carries no billed token split, so
    # approximate input from the prompt and output from the generated text.
    usage = consumers.Usage(
        system_tokens=consumers.est_tokens(consumers.TRIAGE_SYSTEM),
        context_tokens=max(0, consumers.est_tokens(prompt)
                           - consumers.est_tokens(consumers.TRIAGE_SYSTEM)),
        input_tokens=0,
        output_tokens=consumers.est_tokens(generated_text),
    )

    # Demo artifact (slide 16): the route, and the product snapshot it was routed from.
    # Beat 1 shows chat and triage disagreeing about one product, and the snapshot
    # recorded here is the reason they disagree. Best-effort for DISPLAY only -- a
    # capture error is recorded as data, never raised, so the graded answer above is
    # unaffected. parse_strict is a read, not a grade: it reports its own reason and
    # involves no gold value.
    indexed = demo_capture.indexed_product_from(indexed_product)
    try:
        parsed_ok, decision, reason = bedrock.parse_strict(text)
        demo_capture.capture_triage_route(
            ticket, indexed, decision if parsed_ok else None,
            raw_text=generated_text, parse_reason=reason,
            endpoint_name=str(status.handle.get("endpoint_name", "") or ""))
    except Exception as exc:  # noqa: BLE001  display-only; reason recorded as data
        demo_capture.capture_triage_route(
            ticket, indexed, None, raw_text=generated_text,
            capture_error=f"{type(exc).__name__}: {exc}"[:200])
    return text, usage


def teardown_triage_endpoint(handle: dict, *, dry_run: bool = True) -> dict:
    """Delete the endpoint, endpoint config, and model in dependency order (Req 6.3).

    Dry-run by default (production-safety): it lists what WOULD be deleted and changes
    nothing. A REUSED endpoint (`handle["reused"] is True`) is NEVER deleted -- the demo did
    not create it, so tearing it down would remove someone else's resource; this is skipped
    and reported.

    With `dry_run=False` on a created endpoint, delete in dependency order: the endpoint
    first (it references the config and model), then the endpoint config, then the model.
    Prefer the `predictor` object's own delete methods when present
    (`delete_endpoint()` / `delete_model()`), else fall back to the `sagemaker` client on the
    resolved endpoint name. Individual failures are recorded as data, not raised.
    """
    if handle.get("reused") is True:
        return {"dry_run": dry_run, "skipped": "reused endpoint; never deleted",
                "endpoint_name": handle.get("endpoint_name"), "actions": []}

    endpoint_name = handle.get("endpoint_name")
    predictor = handle.get("predictor")
    actions: list[dict] = []

    def record(kind: str, ident, fn):
        if not ident:
            return
        if dry_run:
            actions.append({"would_delete": kind, "id": ident})
            return
        try:
            fn()
            actions.append({"deleted": kind, "id": ident})
        except Exception as exc:  # noqa: BLE001  reason recorded as data
            actions.append({"error": kind, "id": ident,
                            "reason": f"{type(exc).__name__}: {exc}"[:160]})

    # Prefer the predictor object's own delete methods (create path). It tears down the
    # endpoint (and its config) and the model together, matching the JumpStartModel handle.
    if predictor is not None:
        record("endpoint", endpoint_name or "predictor",
               lambda: predictor.delete_endpoint())
        record("model", endpoint_name or "predictor",
               lambda: predictor.delete_model())
        return {"dry_run": dry_run, "actions": actions}

    # Fall back to the sagemaker client on the resolved names (reuse-of-created / name-only).
    sm = None
    try:
        sm = config.aws_client("sagemaker")  # lazy: no boto3 in local mode
    except Exception as exc:  # noqa: BLE001  no client (local mode) -> names stay unresolved
        actions.append({"note": "no sagemaker client; model name not resolved",
                        "reason": f"{type(exc).__name__}: {exc}"[:120]})

    # THE MODEL IS NOT NAMED AFTER THE ENDPOINT. JumpStart creates the model and the
    # endpoint with independently generated names that differ in the millisecond field:
    #     endpoint hf-reasoning-qwen3-...-2026-11-23-03-45-17-605
    #     model    hf-reasoning-qwen3-...-2026-11-23-03-45-17-600
    # so deleting by endpoint name failed with
    #     ValidationException: Could not find model "hf-reasoning-qwen3-...-605"
    # and left the model behind after the endpoint and config were gone.
    #
    # The endpoint CONFIG is what knows the real names, so read them before deleting it.
    # Done in dry run too, so the dry run lists what will actually be removed. `model_name`
    # on the handle (recorded by setup_triage_endpoint) wins when present; this lookup is
    # what rescues receipts written before that field existed.
    model_names: list[str] = []
    recorded = handle.get("model_name")
    if recorded:
        model_names = [recorded]
    elif sm is not None and endpoint_name:
        try:
            desc = sm.describe_endpoint_config(EndpointConfigName=endpoint_name)
            model_names = [v["ModelName"] for v in desc.get("ProductionVariants") or []
                           if v.get("ModelName")]
        except Exception as exc:  # noqa: BLE001  reason as data; fall through to the guess
            actions.append({"note": "could not read model names from the endpoint config",
                            "id": endpoint_name,
                            "reason": f"{type(exc).__name__}: {exc}"[:160]})
    if not model_names and endpoint_name:
        # Last resort, and usually wrong for a JumpStart deploy. Kept so a name-only handle
        # still attempts something, and the failure is recorded rather than silent.
        model_names = [endpoint_name]

    record("endpoint", endpoint_name,
           lambda: sm.delete_endpoint(EndpointName=endpoint_name))
    record("endpoint_config", endpoint_name,
           lambda: sm.delete_endpoint_config(EndpointConfigName=endpoint_name))
    for name in model_names:
        record("model", name, lambda n=name: sm.delete_model(ModelName=n))
    return {"dry_run": dry_run, "actions": actions}


# --------------------------------------------------------------------------
# Preflight: READ-ONLY go/no-go for the notebook-05 real backends
# --------------------------------------------------------------------------
#
# Before an attendee flips the cost guards on (DEMO_BUILD_KB / DEMO_DEPLOY_TRIAGE) and
# lets Step 4 actually create a managed knowledge base and a JumpStart endpoint, this
# tells them which of the deploy prerequisites already hold IN THEIR environment. It is
# strictly NON-MUTATING: import checks, identity/describe/list/get reads, and metadata
# lookups only. It creates nothing, deploys nothing, ingests nothing, and it never raises
# out of `preflight()` -- one broken check degrades to "blocked"/"warn"/"skipped" with a
# reason, and the rest still run.
#
# Each check is a small helper returning a `PreflightCheck`. A check that hits a missing
# permission or a missing dependency reports it as data (status + message), the same way
# the setup_* functions record their failures, rather than crashing the table.

_PF_OK = "ok"
_PF_WARN = "warn"
_PF_BLOCKED = "blocked"
_PF_SKIPPED = "skipped"

# Rank used to fold the per-check statuses into one overall verdict. blocked dominates,
# then warn; skipped never worsens the verdict (a skipped check is "not applicable here",
# not a problem).
_PF_RANK = {_PF_OK: 0, _PF_SKIPPED: 0, _PF_WARN: 1, _PF_BLOCKED: 2}


@dataclass
class PreflightCheck:
    """One non-mutating preflight result: a name, a status, and a human message.

    status is one of "ok" | "warn" | "blocked" | "skipped". `blocked` means a real
    backend cannot deploy until the user fixes it; `warn` is advisory; `skipped` means the
    check does not apply in this environment (for example every check but `mode` when the
    run is local).
    """

    name: str
    status: str
    message: str

    def as_dict(self) -> dict:
        return {"name": self.name, "status": self.status, "message": self.message}


def _pf_guard(name: str, fn) -> PreflightCheck:
    """Run one check helper, converting ANY escaping exception into a blocked result.

    Every helper below is written to return a PreflightCheck rather than raise, but this
    wrapper is the belt-and-braces that keeps the promise in the docstring: one check can
    never abort the others or bubble out of preflight(). A raised exception is recorded as
    data (its type + message), never swallowed silently.
    """
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001  a check must never abort the rest
        return PreflightCheck(name, _PF_BLOCKED,
                              f"check raised {type(exc).__name__}: {exc}"[:200])


def _pf_mode() -> PreflightCheck:
    """1. Mode: notebook 05 only deploys in aws mode (DEMO_MODE=aws)."""
    if config.IS_AWS:
        return PreflightCheck("mode", _PF_OK, "DEMO_MODE=aws (05 can deploy real backends)")
    return PreflightCheck("mode", _PF_SKIPPED,
                          "DEMO_MODE=local: 05 exits before any AWS call and deploys "
                          "nothing; set DEMO_MODE=aws to preview the real backends")


def _pf_identity() -> PreflightCheck:
    """2. Credentials / identity: STS get_caller_identity, read-only.

    blocked if it raises (expired or absent credentials), reporting the error type. When
    it succeeds, reports account + arn, and adds a heuristic note if the ARN looks like an
    admin or a plain assumed-role rather than a SMUS project role. The note is advisory
    only: it never downgrades an otherwise-ok identity to blocked.
    """
    ident = config.aws_session().client("sts").get_caller_identity()
    account = ident.get("Account", "?")
    arn = ident.get("Arn", "?")
    note = ""
    low = arn.lower()
    if "assumed-role/" in low and ("admin" in low or "administrator" in low):
        note = " (looks like an admin role; it may not be the SMUS project role a deploy needs)"
    elif ":user/" in low:
        note = " (an IAM user, not a SMUS project role; a deploy may need the project role)"
    return PreflightCheck("identity", _PF_OK, f"account {account} as {arn}{note}")


def _pf_region() -> PreflightCheck:
    """3. Region: report the configured region (no call)."""
    return PreflightCheck("region", _PF_OK, f"AWS region {config.AWS.region}")


_KB_TRUST_PRINCIPAL = "bedrock.amazonaws.com"


def _pf_kb_role() -> PreflightCheck:
    """3b. Knowledge base role: resolvable, and trusted by bedrock.amazonaws.com.

    The chat backend's real prerequisite, and the one that used to surface only AFTER a
    knowledge base and a doomed data source had been created. Three outcomes:

      * blocked when nothing resolves, or when the resolved ARN is structurally
        unassumable (an SSO reserved role / an IAM user), which no permission fixes;
      * blocked when `iam:GetRole` succeeds and the trust policy does NOT name
        bedrock.amazonaws.com -- the exact condition behind "could not be assumed";
      * warn when the trust policy cannot be read (GetRole denied, or a role in another
        account). Advisory, not blocking: unreadable is not the same as wrong, and the
        SMUS project role is commonly readable only by an admin.

    Read-only: resolve_kb_role() plus at most one iam:GetRole. No create, no deploy.
    """
    role = config.resolve_kb_role()
    if not role:
        return PreflightCheck("kb_role", _PF_BLOCKED,
                              "no knowledge base role resolved: set DEMO_KB_ROLE_ARN to a "
                              "role trusting bedrock.amazonaws.com, or run inside SMUS "
                              "where the project role is auto-detected")

    hopeless = config.unassumable_by_service_reason(role)
    if hopeless:
        return PreflightCheck("kb_role", _PF_BLOCKED,
                              f"{role} cannot be used because {hopeless}; set "
                              f"DEMO_KB_ROLE_ARN (see RUNBOOK)"[:400])

    role_name = role.rsplit("/", 1)[-1]
    try:
        doc = (config.aws_client("iam").get_role(RoleName=role_name)
               .get("Role", {}).get("AssumeRolePolicyDocument") or {})
    except Exception as exc:  # noqa: BLE001  unreadable != wrong; recorded as data
        return PreflightCheck("kb_role", _PF_WARN,
                              f"{role} resolved, but its trust policy could not be read "
                              f"to confirm {_KB_TRUST_PRINCIPAL} "
                              f"({type(exc).__name__}: {exc})"[:400])

    # The document is already JSON-decoded by botocore. Collect every service principal.
    principals: set[str] = set()
    for stmt in doc.get("Statement") or []:
        svc = (stmt.get("Principal") or {}).get("Service")
        if isinstance(svc, str):
            principals.add(svc)
        elif isinstance(svc, list):
            principals.update(str(s) for s in svc)

    if _KB_TRUST_PRINCIPAL not in principals:
        listed = ", ".join(sorted(principals)) or "none"
        return PreflightCheck("kb_role", _PF_BLOCKED,
                              f"{role} does not trust {_KB_TRUST_PRINCIPAL} (trusts: "
                              f"{listed}), so the knowledge base role cannot be assumed. "
                              f"Add the bedrock trust statement from RUNBOOK.md"[:400])

    return PreflightCheck("kb_role", _PF_OK,
                          f"{role} trusts {_KB_TRUST_PRINCIPAL}")


def _pf_sagemaker_import() -> PreflightCheck:
    """4. SageMaker SDK importable: the triage-deploy prerequisite.

    Imports the EXACT symbol `setup_triage_endpoint` uses to deploy on the v2 SDK --
    `sagemaker.jumpstart.model.JumpStartModel` -- so this check passes exactly when the
    real deploy import would. Import only, no client, no deploy.

    The common failure is a MAJOR-VERSION mismatch rather than a missing package: SDK v3
    dropped the whole `sagemaker.jumpstart` namespace in favour of
    `ModelBuilder.from_jumpstart_config(...)`, so `pip install sagemaker` (unpinned) now
    resolves to v3 and this import fails with ModuleNotFoundError. A bare
    "No module named 'sagemaker.jumpstart'" sends people off installing a package they
    already have, so resolve the installed version and name the pin in the message.
    """
    try:
        import importlib.metadata as _md
        version = _md.version("sagemaker")
    except Exception:  # noqa: BLE001  version is for the message only; absence is not the verdict
        version = ""

    try:
        from sagemaker.jumpstart.model import JumpStartModel  # noqa: F401
    except ImportError as exc:
        if version:
            major = version.split(".")[0]
            detail = (f"sagemaker {version} is installed but has no "
                      f"sagemaker.jumpstart ({exc})"
                      if major != "2" else
                      f"sagemaker {version} is installed but the import failed ({exc})")
            fix = ("SDK v3 removed sagemaker.jumpstart; the triage deploy needs v2. Fix: "
                   "%pip install -q 'sagemaker>=2.198,<3' then restart the kernel"
                   if major != "2" else "reinstall sagemaker in this kernel")
        else:
            detail = f"sagemaker not installed in this kernel ({exc})"
            fix = "Fix: %pip install -q 'sagemaker>=2.198,<3' then restart the kernel"
        return PreflightCheck("sagemaker_sdk", _PF_BLOCKED, f"{detail}. {fix}"[:400])

    return PreflightCheck("sagemaker_sdk", _PF_OK,
                          f"sagemaker {version or '(version unknown)'} JumpStartModel "
                          "importable (triage deploy prerequisite)")


def _pf_execution_role() -> PreflightCheck:
    """5. Execution role: config.resolve_execution_role(), read-only.

    ok with the resolved ARN, blocked with a fix hint when it resolves to "" (neither
    real backend can deploy without it). Reports whether the ARN came from the env
    override or the ambient session when that is cheaply knowable (the override is known
    from config without any AWS call).
    """
    override = config.AWS.sm_execution_role_arn
    role = config.resolve_execution_role()
    if not role:
        return PreflightCheck("execution_role", _PF_BLOCKED,
                              "no SageMaker execution role resolved: set DEMO_SM_EXEC_ROLE "
                              "or run inside SMUS where it is auto-detected")
    origin = "env override DEMO_SM_EXEC_ROLE" if (override and role == override) \
        else "ambient session (SageMaker SDK / STS)"
    return PreflightCheck("execution_role", _PF_OK, f"{role} (from {origin})")


# The managed-KB API methods setup_chat_kb / teardown_chat_kb call. Their presence on the
# bedrock-agent client is what makes the managed-KB path usable; a boto3 too old to expose
# them would fail at create time, so surfacing the gap here (hasattr only, no calls) is the
# point of this check. The managed KB indexes S3 via an async ingestion job
# (start_ingestion_job), not inline document ingest, so those are the methods checked.
_KB_API_METHODS = ("create_knowledge_base", "create_data_source",
                   "start_ingestion_job", "get_knowledge_base", "get_data_source")


def _pf_bedrock_agent() -> PreflightCheck:
    """6. bedrock-agent client + managed-KB API present, read-only.

    Creates the `bedrock-agent` client and checks (hasattr, NO calls) that the managed-KB
    API methods setup_chat_kb relies on exist, surfacing boto3-version sensitivity without
    creating anything. Then, best-effort and read-only, list_knowledge_bases to confirm
    the API is callable and to report whether a KB named config.AWS.kb_name already exists
    (reuse). A list failure downgrades to warn, never blocked, because the hasattr result
    is the real prerequisite.
    """
    agent = config.aws_client("bedrock-agent")
    missing = [m for m in _KB_API_METHODS if not hasattr(agent, m)]
    if missing:
        return PreflightCheck("bedrock_agent_kb", _PF_BLOCKED,
                              "bedrock-agent client is missing managed-KB API method(s): "
                              f"{', '.join(missing)} (boto3 likely too old)")
    kb_name = config.AWS.kb_name
    # Optional read-only confirmation the API is callable + reuse detection.
    try:
        existing = _pf_kb_names(agent)
    except Exception as exc:  # noqa: BLE001  list is optional; hasattr is the prerequisite
        return PreflightCheck("bedrock_agent_kb", _PF_OK,
                              "managed-KB API present; list_knowledge_bases not confirmed "
                              f"({type(exc).__name__})")
    if kb_name in existing:
        return PreflightCheck("bedrock_agent_kb", _PF_OK,
                              f"managed-KB API present; a KB named {kb_name!r} already "
                              "exists and would be reused")
    return PreflightCheck("bedrock_agent_kb", _PF_OK,
                          f"managed-KB API present and callable; no KB named {kb_name!r} "
                          "yet (one would be created when DEMO_BUILD_KB is on)")


def _pf_kb_names(agent) -> set:
    """Read-only list of existing knowledge-base names via the bedrock-agent client.

    Paginates when a paginator is available, else a single list call. Returns the set of
    names; raises on a hard list failure so the caller can downgrade to warn.
    """
    names: set = set()
    try:
        pages = agent.get_paginator("list_knowledge_bases").paginate()
    except Exception:  # noqa: BLE001  no paginator -> single call
        pages = [agent.list_knowledge_bases()]
    for page in pages:
        for summary in page.get("knowledgeBaseSummaries", []):
            name = summary.get("name")
            if name:
                names.add(name)
    return names


def _jumpstart_supported_instances(cfg) -> list:
    """Best-effort read of a JumpStart model's supported inference instance types (v2 SDK).

    Tries a small ordered set of KNOWN v2 metadata accessors and returns the list from the
    first one that yields it. Signatures vary across SDK versions, so each attempt is wrapped
    and a failure just falls through to the next; if none work, returns []. The caller turns
    [] into SKIPPED so preflight never crashes on a metadata-lookup mismatch. No deploy, no
    runtime client; specs are read-only metadata.
    """
    # Attempt 1: the JumpStart metadata accessor (present in v2 2.257.6 as a zero-arg class
    # with a static get_model_specs(region, model_id, version) -> JumpStartModelSpecs).
    try:
        from sagemaker.jumpstart.accessors import JumpStartModelsAccessor
        specs = JumpStartModelsAccessor.get_model_specs(
            region=cfg.region, model_id=cfg.qwen_model_id, version=cfg.qwen_model_version)
        supported = list(getattr(specs, "supported_inference_instance_types", None) or [])
        if supported:
            return supported
    except Exception:  # noqa: BLE001  accessor path/signature differs across SDK versions
        pass

    # Attempt 2: the JumpStart utils spec verifier (v2:
    # verify_model_region_and_return_specs(model_id, version, scope, region) -> specs).
    try:
        from sagemaker.jumpstart import utils as ju
        specs = ju.verify_model_region_and_return_specs(
            model_id=cfg.qwen_model_id, version=cfg.qwen_model_version,
            scope="inference", region=cfg.region)
        supported = list(getattr(specs, "supported_inference_instance_types", None) or [])
        if supported:
            return supported
    except Exception:  # noqa: BLE001  util path/signature differs across SDK versions
        pass

    return []


def _pf_jumpstart_instance() -> PreflightCheck:
    """7. JumpStart model + instance allowlist, read-only metadata.

    If sagemaker is importable, look up the model's supported inference instance types via a
    v2-compatible metadata accessor (`_jumpstart_supported_instances`, which tries the
    JumpStart accessor then the utils spec verifier) and report whether
    config.AWS.qwen_instance is in the list. ok if present, warn if the list is readable and
    the instance is NOT in it (a deploy would be rejected), skipped if sagemaker or every
    known accessor path is unavailable. No deploy, no client; specs are metadata. This does
    NOT require the v3-era JumpStartModelsAccessor to behave any particular way -- a mismatch
    degrades to SKIPPED rather than raising.
    """
    try:
        import sagemaker  # noqa: F401
    except ImportError as exc:
        return PreflightCheck("jumpstart_instance", _PF_SKIPPED,
                              f"sagemaker not importable ({exc}); cannot read model specs")
    cfg = config.AWS
    supported = _jumpstart_supported_instances(cfg)
    if not supported:
        return PreflightCheck("jumpstart_instance", _PF_SKIPPED,
                              f"no supported-instance list readable for {cfg.qwen_model_id} "
                              "via any known v2 accessor; skipping instance-allowlist check")
    if cfg.qwen_instance in supported:
        return PreflightCheck("jumpstart_instance", _PF_OK,
                              f"{cfg.qwen_instance} is a supported instance for "
                              f"{cfg.qwen_model_id}")
    return PreflightCheck("jumpstart_instance", _PF_WARN,
                          f"{cfg.qwen_instance} is NOT in the supported list for "
                          f"{cfg.qwen_model_id} ({len(supported)} types); a deploy would "
                          "be rejected. Set DEMO_QWEN_INSTANCE to a supported type")


def _pf_quota() -> PreflightCheck:
    """8. SageMaker endpoint quota for the Qwen instance: best-effort, read-only.

    Quota codes for endpoint usage vary by instance family, so this stays a best-effort
    reminder rather than a hard gate. It reports the instance and notes that G-instance
    endpoint quota is often 0 by default. It never blocks and never fails if the
    service-quotas client or the lookup is unavailable (that degrades to warn).
    """
    cfg = config.AWS
    try:
        config.aws_client("service-quotas")
    except Exception as exc:  # noqa: BLE001  service-quotas optional
        return PreflightCheck("endpoint_quota", _PF_SKIPPED,
                              f"service-quotas client unavailable ({type(exc).__name__}); "
                              f"confirm endpoint quota for {cfg.qwen_instance} by hand")
    return PreflightCheck("endpoint_quota", _PF_WARN,
                          f"confirm SageMaker endpoint-usage quota for {cfg.qwen_instance} "
                          "before deploy; G-instance quota is often 0 by default and must "
                          "be raised through Service Quotas")


def _pf_governed_read(gp=None, read_governed_product=None) -> PreflightCheck:
    """9. Governed read: aws_run.read_governed_product(gp), READ-ONLY.

    read_governed_product reads the subscription or the S3 prefix and creates nothing. This
    reports the source it took (subscription | catalog | local) and the product count, so
    the user sees whether the governed subscription path works for them. warn if it fell
    back to local (neither governed path resolved for this identity).

    A local fallback means TWO things failed in sequence, and they fail for different
    reasons: the subscription read (DataZone subscription + the asset's S3 location) and
    then the direct governed-prefix read. Both are reported, labelled and separately,
    naming the prefix. Reporting only one of them -- and attributing it to the subscription
    -- is how an `s3:ListBucket` denial on the FALLBACK path got read as a broken
    subscription, while the actual subscription reason stayed invisible.

    aws_run is imported lazily here (not at module top) to avoid an import cycle: aws_run
    already imports apps. `read_governed_product` may be injected for hermetic testing.
    """
    if read_governed_product is None:
        from . import aws_run  # lazy: aws_run imports apps, so import here not at top
        read_governed_product = aws_run.read_governed_product
    governed = read_governed_product(gp)
    src = governed.get("source", "?")
    count = len(governed.get("products", {}) or {})
    if src == "local":
        sub = governed.get("subscription_reason") or "not reported"
        direct = governed.get("reason") or "not reported"
        root = governed.get("root") or "(prefix unknown)"
        return PreflightCheck("governed_read", _PF_WARN,
                              f"governed read fell back to local ({count} products); both "
                              f"governed paths failed. subscription read: {sub} | direct "
                              f"read of {root}: {direct}"[:600])
    return PreflightCheck("governed_read", _PF_OK,
                          f"governed read via {src} ({count} products)")


def _pf_guards() -> PreflightCheck:
    """10. Guards: report DEMO_BUILD_KB / DEMO_DEPLOY_TRIAGE so the user sees what a run
    will actually attempt to create. Pure config read; ok regardless of the values."""
    cfg = config.AWS
    return PreflightCheck("guards", _PF_OK,
                          f"DEMO_BUILD_KB={cfg.build_kb}  DEMO_DEPLOY_TRIAGE="
                          f"{cfg.deploy_triage} (a real run attempts creation only when on)")


def preflight(gp=None, *, read_governed_product=None) -> dict:
    """READ-ONLY go/no-go for the notebook-05 real backends. Never raises, never mutates.

    Runs a series of NON-MUTATING checks (import checks, identity/describe/list/get reads,
    metadata lookups only) and returns a structured result the notebook prints as a table:

        {"overall": "ok"|"warn"|"blocked",
         "checks": [{"name", "status", "message"}, ...]}

    In local mode only the `mode` check runs with a real result; every other check is
    reported `skipped` with a note that 05 deploys only in aws mode, and NO AWS call is
    made. In aws mode each check runs behind `_pf_guard`, so one failing check degrades to
    blocked/warn/skipped with its reason and never aborts the rest.

    overall folds the per-check statuses: blocked if any check is blocked, else warn if
    any is warn, else ok. A skipped check never worsens the verdict.

    `gp` is an optional GovernedProductAWS for the governed-read check (built lazily by
    read_governed_product when None). `read_governed_product` may be injected for testing.
    """
    checks: list[PreflightCheck] = []

    mode = _pf_mode()
    checks.append(mode)

    if not config.IS_AWS:
        # Local mode: make no AWS call. Every AWS-dependent check is not applicable here.
        note = "skipped in local mode; 05 deploys real backends only in aws mode"
        for name in ("identity", "region", "kb_role", "sagemaker_sdk", "execution_role",
                     "bedrock_agent_kb", "jumpstart_instance", "endpoint_quota",
                     "governed_read", "guards"):
            checks.append(PreflightCheck(name, _PF_SKIPPED, note))
    else:
        checks.append(_pf_guard("identity", _pf_identity))
        checks.append(_pf_guard("region", _pf_region))
        checks.append(_pf_guard("kb_role", _pf_kb_role))
        checks.append(_pf_guard("sagemaker_sdk", _pf_sagemaker_import))
        checks.append(_pf_guard("execution_role", _pf_execution_role))
        checks.append(_pf_guard("bedrock_agent_kb", _pf_bedrock_agent))
        checks.append(_pf_guard("jumpstart_instance", _pf_jumpstart_instance))
        checks.append(_pf_guard("endpoint_quota", _pf_quota))
        checks.append(_pf_guard("governed_read",
                                lambda: _pf_governed_read(gp, read_governed_product)))
        checks.append(_pf_guard("guards", _pf_guards))

    overall = _PF_OK
    for c in checks:
        if _PF_RANK.get(c.status, 0) > _PF_RANK.get(overall, 0):
            overall = c.status
    if overall == _PF_SKIPPED:  # can only happen if every check skipped; treat as ok-shape
        overall = _PF_OK
    return {"overall": overall, "checks": [c.as_dict() for c in checks]}
