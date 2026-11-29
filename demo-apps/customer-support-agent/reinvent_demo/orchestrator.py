"""Slide-18 orchestration: route ONE request to exactly ONE existing capability.

Slide 18 ("Orchestration: one request, the right app") is the one deck moment with no
implementation behind it. This module adds a supervisor that takes a single user request
and routes it to exactly one of the three capabilities that already exist in `apps.py` —
catalog lookup (`apps.chat_answer_kb`), ticket triage (`apps.triage_classify_qwen`), or
refund decision (`apps.refund_decide_tooluse`) — then emits a slide-18 artifact recording
the routing decision and a reference to the trace behind it.

Two execution paths sit behind ONE cost guard, `DEMO_DEPLOY_ORCHESTRATOR` (default OFF):
a deterministic LOCAL path that routes by keyword rule with no AWS call and emits a
trace-shaped synthetic artifact, and a REAL path (filled in by later tasks) that deploys
the supervisor to Amazon Bedrock AgentCore Runtime and captures the genuine runtime /
session reference plus the X-Ray trace id.

This module is import side-effect free and boto3-free at import time, matching `apps.py`:
any boto3 / AgentCore SDK import is lazy, inside a function that only runs on the guard-on
branch, so importing `orchestrator` in local mode makes no AWS call. The three tool
wrappers, `LocalSupervisor`, the public `route` entry point, and the REAL deploy/invoke/
teardown path are added by tasks 2.2, 2.3, 3, 7, and 8.
"""

from __future__ import annotations

from dataclasses import dataclass, field

# Reuse, do not duplicate: apps carries the three wrapped capabilities + BackendStatus;
# config carries the cost guards; consumers carries Usage; demo_capture carries TraceRef
# and the capture sink. None of these touch AWS at import (config imports boto3 lazily).
from . import apps, config, consumers, demo_capture  # noqa: F401  (reused by tasks 2.2-8)

ROUTES = ("catalog", "triage", "refund")  # the three capabilities the supervisor can pick

# What each route actually calls, and where that lands. One mapping, used by the printed
# walkthrough below, so the path a slide shows cannot drift from the path the code takes:
# these are the same calls the @tool wrappers in orchestrator_runtime/agent.py make.
ROUTE_PATH = {
    "catalog": ("apps.chat_answer_kb(product_id, question, chat_status)",
                "Amazon Bedrock managed knowledge base (retrieve)"),
    "triage": ("apps.triage_classify_qwen(ticket, indexed, policy_index, triage_status)",
               "Amazon SageMaker AI real-time endpoint (constrained decoding)"),
    "refund": ("apps.refund_decide_tooluse(ticket, products_v2, policy_text)",
               "Amazon Bedrock Converse tool use, via a product_lookup tool"),
}


@dataclass
class Capabilities:
    """Resolved handles + governed data the three wrappers need, built once by the notebook.

    These are the SAME objects notebook 05 already produces: the chat and triage
    `apps.BackendStatus` values (carrying their `handle` dicts) and the v2 governed product.
    Holding them here means a tool wrapper assembles a capability's real inputs without the
    supervisor knowing anything about KB ids or endpoint names.
    """

    chat_status: apps.BackendStatus
    triage_status: apps.BackendStatus
    products_v2: dict[str, dict]
    policy_text: str = ""
    policy_index: str = ""
    indexed_products: dict[str, dict] = field(default_factory=dict)


@dataclass
class RouteResult:
    """What one routed request produced: the decision, the tool output, and the trace ref.

    `route` is one of ROUTES or "cannot_route". `tool_result` is the EXACT dict the wrapped
    capability returned (chat answer / triage text wrapped as {"triage": text} / refund
    decision), never reshaped. `trace` is a `demo_capture.TraceRef` (synthetic local, or
    real AgentCore + X-Ray). `reason` explains a cannot_route as data.
    """

    request_id: str
    request: str
    route: str
    tool_name: str
    tool_result: dict
    trace: "demo_capture.TraceRef"
    reason: str = ""
    usage: consumers.Usage | None = None
    # The deployed runtime, when the REAL path actually deployed or reused one. None on the
    # local path AND on a guard-on run that fell back, so it doubles as the honest answer to
    # "did this really go through AgentCore?".
    #
    # It is on the result because `route()` owns the deploy: without it the notebook has no
    # way to record what was created, and notebook 99 reads an "orchestration" receipt key
    # that nothing ever wrote -- so a deployed runtime billed on with no record of its id.
    runtime: "RuntimeHandle | None" = None


# --- Tool wrappers: the ONLY integration point with the three existing capabilities --------
#
# Each is a plain function with a docstring (the Strands tool contract, [sample:agent.py]);
# the `@tool` decorator is applied in `orchestrator_runtime/agent.py` for the hosted agent
# (task 6.1), and the SAME function objects are registered in a local dispatch table for
# `LocalSupervisor` (task 2.3). They wrap, never duplicate, the capabilities in `apps.py`,
# returning each one's exact return dict plus the `consumers.Usage`. One tool body, two
# callers, so hosted and local routing cannot drift (Req 2.3, 2.5).


def catalog_lookup(
    product_id: str, question: str, caps: Capabilities
) -> tuple[dict, consumers.Usage]:
    """Answer a product return-eligibility question from the governed catalog (managed KB)."""
    return apps.chat_answer_kb(product_id, question, caps.chat_status)


def triage_ticket(ticket: dict, caps: Capabilities) -> tuple[dict, consumers.Usage]:
    """Classify a support ticket into a queue and priority with a policy citation."""
    indexed = caps.indexed_products.get(ticket["product_id"], {})
    text, usage = apps.triage_classify_qwen(
        ticket, indexed, caps.policy_index, caps.triage_status
    )
    # Wrap the str result in a dict so RouteResult.tool_result is uniform across all routes.
    return {"triage": text}, usage


def decide_refund(ticket: dict, caps: Capabilities) -> tuple[dict, consumers.Usage]:
    """Decide whether a refund is approved by reading the governed return class via tool use."""
    return apps.refund_decide_tooluse(ticket, caps.products_v2, caps.policy_text)


# --- LocalSupervisor: deterministic routing (guard OFF, no AWS, no RNG) --------------------
#
# The stage-safe rehearsal path. It routes by an explicit keyword rule so the decision is
# legible on a projector and reproducible in the fresh-interpreter notebook runner: the same
# request always yields the same route (no model call, no randomness). A request that matches
# no rule, or is missing the structured field its matched route needs, is a typed in-band
# `cannot_route` outcome with the reason carried as data -- never an exception swallow, and
# never a capability input defaulted from ground truth. This mirrors `consumers.parse_strict`:
# one narrow, typed "could not determine" path, no broad `except`.

# Keyword vocabularies, kept as module constants so the rule reads top-to-bottom. Longest /
# most specific intents are checked first in `decide`. These are lowercased substrings matched
# against the request prompt.
_REFUND_WORDS = ("refund", "money back", "reimburse", "reimbursement")
_TRIAGE_WORDS = ("triage", "route", "queue", "classify", "ticket")
_CATALOG_WORDS = ("return", "eligible", "eligibility", "returnable")

# Which structured field(s) each route needs before a wrapper can be called. A matched route
# missing any of these is reported as `cannot_route` with the reason as data (never defaulted).
_REQUIRED_FIELDS = {
    "refund": ("ticket",),
    "triage": ("ticket",),
    "catalog": ("product_id", "question"),
}


class LocalSupervisor:
    """Keyword-rule router that picks exactly one of ROUTES for a request.

    Deterministic by construction (no model call, no RNG), so the fresh-interpreter notebook
    runner reproduces the same routing every run, as `demo-conventions.md` requires. The rule
    is explicit and legible on a projector: refund intent words -> "refund"; triage/queue
    words -> "triage"; an eligibility question about a product -> "catalog". A request that
    matches no rule, or is missing the fields its matched route needs, yields
    route="cannot_route" with a reason (never a guessed capability).

    The local path is a REHEARSAL of routing mechanics, not model evidence
    (`demo-conventions.md`: "Local mode is a rehearsal of the data mechanics, not model
    evidence"). Its synthetic trace is clearly labelled `mode="local"`, `synthetic=True`, so
    no viewer mistakes it for a real X-Ray trace.
    """

    # Local dispatch table: maps a route to (wrapper, tool_name). It uses the SAME wrapper
    # function objects the hosted agent registers (catalog_lookup / triage_ticket /
    # decide_refund), so local and hosted routing cannot drift (Req 2.5).
    _WRAPPERS = {
        "catalog": (catalog_lookup, "catalog_lookup"),
        "triage": (triage_ticket, "triage_ticket"),
        "refund": (decide_refund, "decide_refund"),
    }

    def decide(self, request: dict) -> tuple[str, str]:
        """Return ``(route, reason)`` for a request by the explicit keyword rule.

        ``route`` is one of ROUTES, or ``"cannot_route"`` with a non-empty ``reason`` as data
        when no intent matches or a matched route is missing a required structured field. Pure
        and deterministic: the same request always yields the same decision.
        """
        prompt = (request.get("prompt") or "").lower()

        # Pick the intent first. Refund intent is checked before triage/catalog because a
        # refund request may also mention a "ticket"; the explicit order is the rule.
        if any(word in prompt for word in _REFUND_WORDS):
            route = "refund"
        elif any(word in prompt for word in _TRIAGE_WORDS):
            route = "triage"
        elif any(word in prompt for word in _CATALOG_WORDS):
            route = "catalog"
        else:
            return (
                "cannot_route",
                f"no routing keyword matched the request prompt: {prompt!r}",
            )

        # A matched route still needs its structured inputs. Report a missing field as data,
        # never default it from gold and never call a wrapper on incomplete input.
        missing = [f for f in _REQUIRED_FIELDS[route] if not request.get(f)]
        if missing:
            return (
                "cannot_route",
                f"route {route!r} requires {', '.join(missing)} but the request did not carry it",
            )

        return (route, "")

    def run(self, request: dict, caps: Capabilities, request_id: str) -> RouteResult:
        """Route ONE request locally: decide, call the matching wrapper, build a synthetic
        TraceRef, and return a fully-populated RouteResult. Makes no AWS call.

        On ``cannot_route`` no wrapper is called: ``tool_name=""``, ``tool_result={}``,
        ``usage=None``, and the trace records only the (undetermined) route decision.
        """
        route, reason = self.decide(request)
        prompt = request.get("prompt", "")

        if route == "cannot_route":
            trace = demo_capture.TraceRef(
                mode="local",
                synthetic=True,
                spans=[{"name": "route_decision", "attributes": {"route": route}}],
            )
            return RouteResult(
                request_id=request_id,
                request=prompt,
                route=route,
                tool_name="",
                tool_result={},
                trace=trace,
                reason=reason,
                usage=None,
            )

        wrapper, tool_name = self._WRAPPERS[route]
        # Assemble each wrapper's required args from the request. The dispatch keeps local and
        # hosted paths on the same wrapper functions, so the two cannot diverge.
        if route == "catalog":
            tool_result, usage = wrapper(request["product_id"], request["question"], caps)
        else:  # "triage" | "refund" -- both take the ticket plus caps
            tool_result, usage = wrapper(request["ticket"], caps)

        trace = demo_capture.TraceRef(
            mode="local",
            synthetic=True,
            spans=[
                {"name": "route_decision", "attributes": {"route": route}},
                {"name": f"tool.{tool_name}", "attributes": {"route": route}},
                {"name": "tool_result", "attributes": {"keys": sorted(tool_result)}},
            ],
        )
        return RouteResult(
            request_id=request_id,
            request=prompt,
            route=route,
            tool_name=tool_name,
            tool_result=tool_result,
            trace=trace,
            reason=reason,
            usage=usage,
        )


# --- route: the public entry point -------------------------------------------------------
#
# One request in, one RouteResult out. `route` honours the ONE cost guard
# `DEMO_DEPLOY_ORCHESTRATOR` (read as `config.AWS.deploy_orchestrator`): guard OFF (default)
# runs the deterministic `LocalSupervisor` with no AWS call; guard ON runs the hosted
# AgentCore runtime. The REAL path functions (`deploy_orchestrator` / `invoke_orchestrator`)
# are implemented by later tasks 7/8 and may not exist yet, so the guard-on branch imports
# them lazily and, if they are absent, records the reason as data and falls back to local --
# this task adds only the branch + lazy-import seam, not the REAL path itself. ALL
# boto3 / AgentCore imports stay lazy inside the guard-on branch so importing `orchestrator`
# (and running in local mode) makes no AWS call.


def route(request: dict, caps: Capabilities, *, request_id: str | None = None) -> RouteResult:
    """Route ONE request to the right capability and return a RouteResult.

    `request` carries a free-text `prompt` plus any structured fields a capability needs
    (`product_id`, `question`, `ticket`). Honours DEMO_DEPLOY_ORCHESTRATOR
    (`config.AWS.deploy_orchestrator`):
      guard OFF -> `LocalSupervisor` (deterministic, synthetic trace, no AWS);
      guard ON  -> the hosted AgentCore runtime (REAL path, lazy boto3; tasks 7/8).
    Writes the slide-18 artifact as a DISPLAY-ONLY side effect, then returns the result.

    Capture is a side effect: a capture failure is recorded in the artifact's `capture_error`
    (reason as data) and never propagates out of `route`, and the returned
    `route`/`tool_name`/`tool_result` are identical whether capture succeeded or raised.
    """
    # Stable id for the RouteResult and the artifact filename when the caller gives none.
    if request_id is None:
        import uuid

        request_id = uuid.uuid4().hex

    # `config.AWS` is instantiated at import; `deploy_orchestrator` is added by task 5, so
    # read it defensively -- absent means guard OFF (the local, no-AWS default).
    deploy = getattr(config.AWS, "deploy_orchestrator", False)

    if not deploy:
        # Default path: deterministic local routing, no AWS call.
        result = LocalSupervisor().run(request, caps, request_id)
    else:
        # Guard ON: the REAL AgentCore path. Keep every boto3 / AgentCore import lazy and
        # inside this branch. The REAL functions are implemented by tasks 7/8 and may not
        # exist yet; if they are absent, record the reason as data and fall back to local
        # (never `except Exception: pass`). This task adds only the branch + lazy-import seam.
        try:
            from . import orchestrator as _self  # the module this function lives in

            deploy_fn = getattr(_self, "deploy_orchestrator", None)
            invoke_fn = getattr(_self, "invoke_orchestrator", None)
            if deploy_fn is None or invoke_fn is None:
                raise NotImplementedError(
                    "REAL AgentCore path (deploy_orchestrator / invoke_orchestrator) "
                    "is not available in this build"
                )
            # Deploy (or reuse) the runtime, then invoke it. `handle` is carried out on the
            # RouteResult so the notebook can record it for teardown: this deploy CREATES a
            # billable AgentCore runtime, and a handle that never leaves this function is a
            # resource nothing can later delete.
            ok, handle, deploy_reason = deploy_fn(caps=caps)
            if not ok:
                # The deploy already said why it failed. Do NOT invoke.
                #
                # Invoking anyway was the original behaviour and it hid the failure three
                # ways: a handle with no runtime arn cannot be invoked, the resulting
                # empty tool_result became `cannot_route`, and `invoke_reason or reason`
                # then preferred the invoke error (a symptom) over the deploy reason (the
                # root cause). The notebook saw a non-None `runtime` and printed "routed
                # through the hosted AgentCore runtime" with every field blank.
                result = LocalSupervisor().run(request, caps, request_id)
                failed = f"deploy_orchestrator failed: {deploy_reason}"
                result.reason = (f"{result.reason}; {failed}" if result.reason else failed)
                # A LATE failure still leaves a BILLABLE runtime: create_agent_runtime
                # succeeds and populates the handle before the READY poll, the
                # platformVersion read-back, and the endpoint create, any of which can
                # return ok=False. Carry the handle in that case so the notebook records
                # it for notebook 99. When nothing was created the handle stays out, so
                # no caller can read an empty handle as a runtime that exists.
                if handle.agent_runtime_arn:
                    result.runtime = handle
            else:
                envelope, trace, invoke_reason = invoke_fn(handle, request)
                # The hosted agent returns {route, tool_name, tool_result, agent_text}.
                # Unwrapping the nested tool_result is what makes a hosted RouteResult
                # structurally identical to a local one: before this, tool_result carried
                # the envelope's own route/tool_name/agent_text keys as well, so the same
                # routed answer looked different in the slide-18 artifact depending on
                # which path produced it. A body without the nested key falls back to the
                # whole dict, so a non-conforming response behaves as it did.
                inner = envelope.get("tool_result")
                tool_result = inner if isinstance(inner, dict) else envelope
                # A reason the AGENT reports (no tool called, context unavailable) is as
                # much data as one the transport reports, and must not be dropped.
                agent_reason = str(envelope.get("reason", "") or "")
                reasons = [r for r in (invoke_reason, agent_reason, deploy_reason) if r]
                result = RouteResult(
                    request_id=request_id,
                    request=request.get("prompt", ""),
                    route=str(envelope.get("route", "")) or "cannot_route",
                    tool_name=str(envelope.get("tool_name", "")),
                    tool_result=tool_result,
                    trace=trace,
                    reason="; ".join(reasons),
                    runtime=handle,
                )
        except Exception as exc:  # noqa: BLE001  reason as data; fall back to local
            fallback_reason = (
                f"REAL path unavailable, fell back to local: "
                f"{type(exc).__name__}: {exc}"[:_REASON_LIMIT]
            )
            result = LocalSupervisor().run(request, caps, request_id)
            # Record the fall-back reason as data without discarding any local reason.
            result.reason = (
                f"{result.reason}; {fallback_reason}" if result.reason else fallback_reason
            )

    # Capture as a DISPLAY-ONLY side effect. A capture failure is recorded in the artifact's
    # `capture_error` (reason as data) and never propagates: the returned route / tool_name /
    # tool_result are identical whether capture succeeded or raised. Mirrors the chat / refund
    # capture wiring in apps.py.
    try:
        demo_capture.capture_orchestration(
            request_id,
            request,
            result.route,
            result.tool_name,
            result.tool_result,
            result.trace,
            reason=result.reason,
        )
    except Exception as exc:  # noqa: BLE001  display-only; reason recorded as data
        # Re-invoke with the reason as data. If even this fails, the capture sink itself is
        # broken; swallow it here (reason already recorded) so a display-only side effect can
        # never propagate out of `route` and change the returned answer.
        try:
            demo_capture.capture_orchestration(
                request_id,
                request,
                result.route,
                result.tool_name,
                result.tool_result,
                result.trace,
                reason=result.reason,
                capture_error=f"{type(exc).__name__}: {exc}"[:_REASON_LIMIT],
            )
        except Exception:  # noqa: BLE001  capture sink unusable; already recorded as data
            pass

    return result


# ==========================================================================================
# REAL path (guard ON): deploy the supervisor to Amazon Bedrock AgentCore Runtime.
# ==========================================================================================
#
# Everything below runs ONLY on the guard-on branch (`DEMO_DEPLOY_ORCHESTRATOR=1`). To keep
# `orchestrator` import side-effect free and boto3-free in local mode, EVERY boto3 / botocore
# / subprocess (uv) / zipfile import is LAZY -- declared inside the function that uses it,
# never at module scope. Importing this module (and routing in local mode) therefore makes
# no AWS call and does not require boto3 to be installed.
#
# The AWS layer may catch exceptions, but -- like `aws.GovernedProductAWS._note` and
# `apps._wait_kb_active` -- every caught failure is recorded AS DATA (the operation name plus
# the error type and message) and returned to the caller; never `except Exception: pass`. The
# deterministic routing core above stays exception-free; this is the one layer allowed to
# catch, and only because a broken deploy must be diagnosable on screen and fall back to local.
#
# The confirmed-but-fragile boto3 shapes are each isolated to one helper so a future SDK
# change touches one place, the convention the design calls for:
#   * the Cognito inbound authorizer    -> `_cognito_authorizer`
#   * the arm64 zip build + S3 upload    -> `_build_arm64_zip` / `_upload_code_zip`
# (`invoke_agent_runtime` / `_xray_trace_ref` / teardown are tasks 8/9, not implemented here.)


@dataclass
class RuntimeHandle:
    """Ids / arns of the deployed AgentCore runtime, for invoke and teardown (design §3.2).

    Persisted to the namespaced apps receipt in `.demo_state/` (config.apps_state_path())
    by the notebook so a later invoke or teardown
    can address the runtime it created. `reused=True` means `DEMO_ORCH_RUNTIME_ARN` was set
    and nothing was deployed, so teardown must NEVER delete it (Req 7.3).
    """

    agent_runtime_id: str = ""
    agent_runtime_arn: str = ""
    endpoint_name: str = "default"
    s3_bucket: str = ""
    s3_prefix: str = ""
    role_arn: str = ""
    reused: bool = False


# The runtime platform version this demo asks for when the SDK can express it.
_PLATFORM_VERSION = "V2"

# How much of an AWS error message to keep in a reason.
#
# These reasons were cut at 200 characters, which twice removed the only actionable part.
# The role failure arrived as
#     ValidationException: ... Role validation failed for 'arn:aws:iam::...:role/data
# with the sentence naming what was wrong falling off the end, and the parameter failure
# lost the list of accepted parameters the same way. A deploy failure is read once, by
# someone who needs to act on it, so it gets room.
_REASON_LIMIT = 800


def _models_param(client, operation: str, param: str) -> bool:
    """Does this botocore model `param` as an input to `operation`?

    botocore validates a request against its own service model before sending, so passing
    a parameter it does not know fails client-side with ParamValidationError and nothing
    reaches AWS. The AgentCore API moves faster than the SDK, so a parameter can be
    documented and optional while the installed botocore still rejects it. Probing the
    model is what lets the deploy use a newer field when it is available and skip it
    cleanly when it is not.

    Returns False on any failure to read the model: the caller then omits an optional
    parameter, which is the safe direction. The caller records which branch it took.
    """
    try:
        shape = client.meta.service_model.operation_model(operation).input_shape
        return bool(shape is not None and param in shape.members)
    except Exception:  # noqa: BLE001  unreadable model -> omit the optional parameter
        return False


def _cognito_authorizer(cfg) -> dict | None:
    """Build the AgentCore inbound JWT authorizer, or None when no inbound auth is configured.

    Returns the `authorizerConfiguration` value for `create_agent_runtime`: a Cognito
    `customJWTAuthorizer` carrying `discoveryUrl` (the user pool's OpenID configuration URL)
    and `allowedClients` (the app client ids). When `cfg.cognito_discovery_url` is empty,
    inbound auth is omitted entirely by returning None, and the slide-18 artifact records
    "no inbound authorizer configured" (Req 6.3).

    CONFIRMED (boto3 1.43.98): `authorizerConfiguration.customJWTAuthorizer` has the keys
    `discoveryUrl` (required, string) and `allowedClients` (list of string). This is the ONE
    place the authorizer shape is constructed so a future SDK change touches a single helper
    (Req 6.1). `[sample:deploy.py param table]`
    """
    discovery_url = getattr(cfg, "cognito_discovery_url", "") or ""
    if not discovery_url:
        return None
    return {
        "customJWTAuthorizer": {
            "discoveryUrl": discovery_url,
            "allowedClients": list(getattr(cfg, "cognito_allowed_clients", []) or []),
        }
    }


# --- arm64 packaging + S3 upload (isolated helpers) ---------------------------------------
#
# The AgentCore runtime is linux/arm64 and does NOT `pip install` at startup, so the deps are
# pre-compiled for aarch64 and shipped inside the zip, exactly as the sample's build step does
# `[sample:deploy.py]`:
#   uv pip install --python-platform aarch64-manylinux2014 --python-version 3.13
#                  --only-binary :all: -r requirements.txt --target <build-dir>
# The runtime payload (`agent.py`, `requirements.txt`) plus the compiled deps are zipped and
# uploaded to s3://<bucket>/<prefix>/code.zip, whose bucket/prefix are stored on the handle.


def _runtime_payload_dir():
    """Absolute path to `reinvent_demo/orchestrator_runtime/` (the zip contents)."""
    import pathlib

    return pathlib.Path(__file__).resolve().parent / "orchestrator_runtime"


def _build_arm64_zip(cfg, caps: Capabilities | None = None) -> tuple[str, str]:
    """Build the arm64 runtime zip and return `(zip_path, reason)`.

    Pre-compiles the runtime deps for aarch64 with `uv pip install --python-platform
    aarch64-manylinux2014 --python-version 3.13 --only-binary :all:` into a staging dir, lays
    the payload source (`agent.py`, `requirements.txt`) beside them, and zips the lot to a
    temp `code.zip`. `[sample:deploy.py]`

    Returns `(zip_path, "")` on success or `("", reason)` on failure (reason as data: the
    step that failed plus the error / stderr). subprocess, shutil, zipfile and tempfile are
    imported lazily so local mode never pulls them in.
    """
    import pathlib
    import shutil
    import subprocess
    import tempfile
    import zipfile

    payload_dir = _runtime_payload_dir()
    requirements = payload_dir / "requirements.txt"
    if not payload_dir.is_dir():
        return "", f"runtime payload dir not found: {payload_dir}"

    uv = shutil.which("uv")
    if uv is None:
        return "", "uv not found on PATH (required to pre-compile arm64 deps) [sample:deploy.py]"

    stage = pathlib.Path(tempfile.mkdtemp(prefix="aim363_orch_"))
    build_dir = stage / "build"
    build_dir.mkdir(parents=True, exist_ok=True)

    # 1. Pre-compile the arm64 deps into build_dir (no startup pip install on the runtime).
    if requirements.is_file():
        cmd = [
            uv, "pip", "install",
            "--python-platform", "aarch64-manylinux2014",
            "--python-version", "3.13",
            "--only-binary", ":all:",
            "-r", str(requirements),
            "--target", str(build_dir),
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        except Exception as exc:  # noqa: BLE001  reason as data; never `except: pass`
            return "", f"uv pip install failed to run: {type(exc).__name__}: {exc}"[:_REASON_LIMIT]
        if proc.returncode != 0:
            tail = (proc.stderr or proc.stdout or "").strip()[-200:]
            return "", f"uv pip install exited {proc.returncode}: {tail}"

    # 2. Copy the payload source (agent.py + requirements.txt) alongside the compiled deps,
    # AND the reinvent_demo package that agent.py imports.
    #
    # The package was missing, and the symptom pointed somewhere else entirely:
    #     RuntimeClientError: Runtime initialization time exceeded.
    #     Please make sure that initialization completes in 30s.
    # Nothing was slow. `agent.py` does `from reinvent_demo import apps, config` at module
    # scope, the package was not in the archive, the import raised, the process never bound
    # its port, and AgentCore reported the silence as a timeout.
    #
    # Only the modules are copied, not the whole tree: __pycache__ holds x86 bytecode the
    # arm64 runtime cannot use (the direct-deploy guide calls this out), and
    # orchestrator_runtime/ would nest a second copy of agent.py inside the package.
    # Verified that `apps` and `config` import with pandas and pyarrow blocked, so the
    # runtime needs neither and the archive stays small.
    try:
        for item in payload_dir.iterdir():
            if item.is_file():
                shutil.copy2(item, build_dir / item.name)
        pkg_src = pathlib.Path(__file__).resolve().parent
        shutil.copytree(
            pkg_src, build_dir / pkg_src.name,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "orchestrator_runtime"),
            dirs_exist_ok=True,
        )
        # 2b. The capability inputs the agent's tools read. Without this the supervisor
        # routes correctly and every tool it routes to raises KeyError.
        if caps is not None:
            (build_dir / _CONTEXT_FILE).write_text(_runtime_context_blob(caps))
    except Exception as exc:  # noqa: BLE001  reason as data
        return "", f"staging runtime payload failed: {type(exc).__name__}: {exc}"[:_REASON_LIMIT]

    # 3. Zip the staging dir into code.zip.
    zip_path = stage / "code.zip"
    try:
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for path in build_dir.rglob("*"):
                if path.is_file():
                    zf.write(path, path.relative_to(build_dir).as_posix())
    except Exception as exc:  # noqa: BLE001  reason as data
        return "", f"zipping runtime payload failed: {type(exc).__name__}: {exc}"[:_REASON_LIMIT]

    return str(zip_path), ""


# The qualifier `invoke_orchestrator` targets. AgentCore creates a `DEFAULT` endpoint with
# every runtime, so this is the one to invoke and nothing needs to create it.
_INVOKE_QUALIFIER = "DEFAULT"

# Environment variable carrying the fingerprint of the code a runtime is serving.
#
# Reuse had no way to tell that a deployed runtime was running OLD code. The packaging fix
# that added reinvent_demo to the archive could not reach a runtime that already existed,
# so reuse kept serving the broken build and the same initialization timeout came back
# with the fix already committed.
#
# The fingerprint lives on the RUNTIME rather than in the receipt on purpose: it survives
# the receipt being lost or overwritten, which has already happened once, and
# GetAgentRuntime hands it back.
_DIGEST_ENV = "AIM363_SOURCE_DIGEST"


# The file the hosted agent reads to populate its runtime context, written into the archive
# at build time. See `_runtime_context_blob`.
_CONTEXT_FILE = "runtime_context.json"

# Where the hosted agent keeps the state directories that importing config creates. The
# archive unpacks into a read-only /var/task, so this has to be somewhere writable.
_RUNTIME_STATE_DIR = "/tmp/aim363-state"  # noqa: S108  the container's writable path


def _runtime_context_blob(caps: Capabilities) -> str:
    """Serialise the capability inputs the hosted agent needs, as JSON.

    `agent.py` holds a `_RUNTIME_CONTEXT` dict that nothing populated, so `_ctx()` raised
    KeyError on the first tool call: the supervisor could route, and then every tool it
    routed to failed. This is what fills it.

    The data is SHIPPED rather than regenerated inside the runtime. `source.generate()` is
    deterministic and fast enough (0.05s, no pandas), so regenerating was tempting, but it
    couples the hosted agent's products to the runtime's env matching the notebook's seed
    and sizing exactly. A product set that differs by one rewritten description gives a
    confidently wrong refund answer with nothing to indicate it. Shipping the exact dict
    the notebook routed against removes that coupling: 0.39 MB in a 51 MB archive.

    Only the two ids are carried for the backends, not the BackendStatus objects: the
    runtime reconstructs those literally. It must never call `setup_chat_kb` or
    `setup_triage_endpoint`, because those CREATE resources, and a hosted agent that
    deploys a knowledge base on startup is a hosted agent that bills on startup.
    """
    import json

    chat = caps.chat_status
    triage = caps.triage_status
    kb_id = (chat.handle.get("knowledge_base_id") if chat is not None else "") or ""
    endpoint = (triage.handle.get("endpoint_name") if triage is not None else "") or ""
    return json.dumps({
        "schema": 1,
        "mode": config.MODE,
        "region": config.AWS.region,
        # chat_answer_kb reads status.handle["knowledge_base_id"] and nothing else.
        "knowledge_base_id": kb_id,
        # The triage reuse path reads status.handle["endpoint_name"]; the create path's
        # `predictor` object cannot be serialised and is not needed.
        "triage_endpoint_name": endpoint,
        "policy_text": caps.policy_text,
        "policy_index": caps.policy_index,
        "products_v2": caps.products_v2,
    }, default=str)


def _source_digest(caps: Capabilities | None = None) -> str:
    """A stable fingerprint of everything that goes into the agent's archive.

    Hashes the payload files (`agent.py`, `requirements.txt`) and the `reinvent_demo`
    modules, by relative path and content, in sorted order.

    Deliberately NOT a hash of the built zip: `uv pip install` and zip metadata vary
    between builds, so the archive differs byte-for-byte every time even when the source
    is identical. Hashing the inputs means an unchanged checkout reuses without paying for
    a one-minute build, and a single edited line triggers an update.
    """
    import hashlib
    import pathlib

    h = hashlib.sha256()
    payload_dir = _runtime_payload_dir()
    pkg_dir = pathlib.Path(__file__).resolve().parent

    files: list[tuple[str, pathlib.Path]] = []
    for item in sorted(payload_dir.glob("*")):
        if item.is_file():
            files.append((f"payload/{item.name}", item))
    for item in sorted(pkg_dir.rglob("*.py")):
        if "__pycache__" in item.parts or "orchestrator_runtime" in item.parts:
            continue
        files.append((f"pkg/{item.relative_to(pkg_dir).as_posix()}", item))

    for rel, path in sorted(files):
        h.update(rel.encode())
        h.update(b"\0")
        try:
            h.update(path.read_bytes())
        except OSError:
            # An unreadable source file must change the digest, not be skipped: skipping
            # would make a broken checkout look identical to a good one.
            h.update(b"<unreadable>")
        h.update(b"\0")

    # The shipped context is part of what the runtime serves, so it belongs in the
    # fingerprint. Without it, pointing the demo at a NEW knowledge base would leave the
    # runtime answering from the old one, with the code unchanged and reuse seeing nothing
    # to update. That is the same class of silent staleness the fingerprint exists for.
    if caps is not None:
        h.update(b"context\0")
        h.update(_runtime_context_blob(caps).encode())
    return h.hexdigest()


def _recorded_runtime_arn() -> str:
    """The runtime ARN a previous run of this demo recorded, or "".

    Ownership only, exactly as `apps._recorded_triage_endpoint` does it for the endpoint.
    A runtime named in our own receipt was created by an earlier run of this demo, so
    notebook 99 should still delete it. A runtime that merely matches the configured name
    is treated as somebody else's, because the name is not namespaced and two people
    running this demo in one account would both call it `aim363_orchestrator`.
    """
    import json

    path = config.apps_state_path()
    if not path.is_file():
        return ""
    try:
        receipt = json.loads(path.read_text())
    except (OSError, ValueError):
        return ""
    return str((receipt.get("orchestration") or {}).get("agent_runtime_arn") or "")


def _discover_agent_runtime(control, cfg,
                            caps: "Capabilities | None" = None,
                            ) -> tuple["RuntimeHandle | None", str, bool]:
    """Find a runtime already using our configured name.

    Returns `(handle, reason, stale)`.

      handle None, stale False   nothing usable; create one
      handle set,  stale False   serving the current code; reuse it, build nothing
      handle set,  stale True    exists but serving OLD code; update it in place

    A reason beginning `BLOCKED` means the name is taken by a runtime that must NOT be
    reused (failed, or still being created), so a create would hit ConflictException and
    the caller should surface this rather than that.

    Creates nothing, which is why the caller runs it before resolving the role, building
    the arm64 zip and uploading 51 MB to S3.
    """
    name = getattr(cfg, "orchestrator_runtime_name", "") or ""
    if not name:
        return None, "no runtime name configured", False

    try:
        matches = []
        paginator = control.get_paginator("list_agent_runtimes")
        for page in paginator.paginate():
            for rt in page.get("agentRuntimes") or []:
                if rt.get("agentRuntimeName") == name:
                    matches.append(rt)
    except Exception as exc:  # noqa: BLE001  reason as data; caller proceeds to create
        return None, f"could not list runtimes: {type(exc).__name__}: {exc}"[:_REASON_LIMIT], False

    if not matches:
        return None, f"no existing runtime named {name}; deploying one", False

    rt = matches[0]
    status = str(rt.get("status", "") or "")
    runtime_id = str(rt.get("agentRuntimeId", "") or "")
    runtime_arn = str(rt.get("agentRuntimeArn", "") or "")

    if status != "READY":
        # Do not reuse a runtime that is not serving, and do not pretend a create would
        # work: the name is taken either way.
        return None, (
            f"BLOCKED: a runtime named {name} already exists ({runtime_id}) with status "
            f"{status!r}, so it cannot be reused and the name cannot be reused either. "
            f"Wait for it to reach READY, or delete it: aws bedrock-agentcore-control "
            f"delete-agent-runtime --region {cfg.region} --agent-runtime-id {runtime_id}"
        ), False

    recorded = _recorded_runtime_arn()
    ours = bool(runtime_arn) and runtime_arn == recorded
    handle = RuntimeHandle(
        agent_runtime_id=runtime_id,
        agent_runtime_arn=runtime_arn,
        endpoint_name=_INVOKE_QUALIFIER,
        role_arn=str(rt.get("roleArn", "") or ""),
        # Same teardown rule as the triage endpoint: reused=True is never deleted. False
        # only when our own receipt names this ARN, because then an earlier run of THIS
        # demo created it and leaving it running is the leak.
        reused=not ours,
    )
    owner = ("recorded by an earlier run of this demo"
             if ours else "not in our receipt, so teardown will leave it alone")

    # Is it serving the code in this checkout? Read the fingerprint off the runtime.
    want = _source_digest(caps)
    try:
        detail = control.get_agent_runtime(agentRuntimeId=runtime_id)
        have = str((detail.get("environmentVariables") or {}).get(_DIGEST_ENV, "") or "")
        handle.role_arn = handle.role_arn or str(detail.get("roleArn", "") or "")
    except Exception as exc:  # noqa: BLE001  cannot tell -> treat as stale and update
        return handle, (f"found the READY runtime {name} ({runtime_id}) but could not read "
                        f"its code fingerprint ({type(exc).__name__}); updating it to be "
                        f"sure it serves this checkout. {owner}."), True

    if have == want:
        return handle, (f"reusing the READY runtime {name} ({runtime_id}); it already "
                        f"serves this checkout (fingerprint {want[:12]}). {owner}. "
                        f"Built and uploaded nothing."), False

    was = f"{have[:12]}" if have else "absent"
    return handle, (f"the READY runtime {name} ({runtime_id}) serves DIFFERENT code "
                    f"(fingerprint {was}, this checkout is {want[:12]}); updating it in "
                    f"place. {owner}."), True


def _upload_code_zip(cfg, zip_path: str) -> tuple[str, str, str]:
    """Upload the built zip and return `(bucket, key, reason)` for the S3Location.

    The second element is the FULL OBJECT KEY, ending in `code.zip`, not the directory it
    sits in. That matters because AgentCore's S3Location field is named `prefix` while the
    service resolves it to a single object:

        's3': {'bucket': ..., 'prefix': f"{agent_name}/deployment_package.zip"}

    which is the shape in the direct-code-deployment guide, and is corroborated by
    S3Location carrying a `versionId` for "the version ID of the Amazon S3 object". Passing
    the directory instead produced

        ValidationException: S3 object must be in .zip format. ZIP your code and try again.

    which reads like a packaging problem and is really a pointing problem: the zip was
    uploaded correctly and the service was handed the folder above it.

    The bucket is the demo bucket (`cfg.bucket`) and the key is derived from the configured
    demo prefix so the runtime code sits beside the rest of the demo's S3 state. Mirrors the
    `s3.upload_file(...)` convention in `apps.py` / `training.py`. boto3 reaches AWS only
    through `config.aws_client`, the one place a session is created. Returns `("", "", reason)`
    on failure (reason as data).
    """
    bucket = getattr(cfg, "bucket", "") or ""
    if not bucket:
        return "", "", "no S3 bucket configured (cfg.bucket is empty)"
    prefix = f"{getattr(cfg, 'prefix', '') or ''}/orchestrator".strip("/")
    key = f"{prefix}/code.zip"
    try:
        s3 = config.aws_client("s3")  # lazy: no boto3 session in local mode
        s3.upload_file(zip_path, bucket, key)
    except Exception as exc:  # noqa: BLE001  reason as data; never `except: pass`
        return "", "", f"s3 upload_file to s3://{bucket}/{key} failed: {type(exc).__name__}: {exc}"[:_REASON_LIMIT]
    return bucket, key, ""


def _poll_runtime_ready(control, agent_runtime_id: str, *, timeout_s: float = 600.0,
                        poll_s: float = 10.0) -> tuple[str, str]:
    """Poll `get_agent_runtime` until the runtime leaves its transient state.

    Returns `(status, failure_reason)`. Mirrors `apps._wait_kb_active`: a bounded loop
    (fixed attempts, sleep between polls), the reason recorded as data, never
    `except Exception: pass`. `READY` is success. A status ending in `_FAILED` is terminal
    and its `failureReason` is returned as data `[sample:deploy.py]`. A poll error is
    returned as a synthetic terminal status; on timeout the last observed status is returned.
    """
    import time

    tries = max(1, int(timeout_s / poll_s))
    last = "UNKNOWN"
    for i in range(tries):
        try:
            resp = control.get_agent_runtime(agentRuntimeId=agent_runtime_id)
        except Exception as exc:  # noqa: BLE001  poll error recorded as data, not raised
            return f"poll_error", f"get_agent_runtime failed: {type(exc).__name__}: {exc}"[:160]
        last = resp.get("status") or "UNKNOWN"
        if last == "READY":
            return last, ""
        if last.endswith("_FAILED"):  # CREATE_FAILED / UPDATE_FAILED -> terminal
            return last, str(resp.get("failureReason") or "")[:200]
        if i < tries - 1:
            time.sleep(poll_s)
    return last, f"timeout after {timeout_s:g}s (last status: {last})"


def deploy_orchestrator(*, caps: Capabilities) -> tuple[bool, RuntimeHandle, str]:
    """Deploy the supervisor to AgentCore Runtime; return `(ok, RuntimeHandle, reason)`.

    Guard-on create path, following the awslabs sample `[sample:deploy.py]`. Steps:
      0. reuse-by-arn: if `cfg.orchestrator_agent_runtime_arn` is set, build a handle with
         `reused=True` and deploy NOTHING -> `(True, handle, "reused")` (Req 4.5).
      1. resolve an execution role via `config.resolve_execution_role()`; if none resolves,
         return `(False, handle, reason)` as data so the notebook offers a local fallback
         (Req 8.3).
      2. build the arm64 zip over `orchestrator_runtime/` and upload it to S3 (Req 4.3).
      3. `control = config.aws_client("bedrock-agentcore-control")`;
         `create_agent_runtime(..., authorizerConfiguration=_cognito_authorizer(cfg) when
         not None)`, plus `platformVersion="V2"` ONLY when the installed botocore models
         that parameter (see `_models_param`): botocore rejects an unmodelled parameter
         client-side, and the AgentCore API documents fields the SDK has not shipped yet.
      4. poll `get_agent_runtime` until `READY`, failing on a `*_FAILED` suffix with
         `failureReason` as data (Req 5.1, 5.2); then the `platformVersion` read-back,
         which grades only what was requested: `V2` ok, a different value -> fail, absent
         -> warn, and not-requested -> warn naming the SDK version (Req 5.3).
      5. `create_agent_runtime_endpoint(agentRuntimeId=..., name="default")`.

    `ok=False` on any failure, with the reason recorded as data (operation + error). Never
    `except Exception: pass`. ALL boto3 imports are lazy and reached only through
    `config.aws_client`, so importing this module in local mode makes no AWS call.
    """
    cfg = config.AWS
    handle = RuntimeHandle()

    # 0. Reuse-by-arn: deploy nothing, so an owner can point the demo at a runtime that
    # already exists (mirrors qwen_endpoint_name reuse). This wins before any AWS call.
    reuse_arn = getattr(cfg, "orchestrator_agent_runtime_arn", "") or ""
    if reuse_arn:
        handle.agent_runtime_arn = reuse_arn
        handle.reused = True
        return True, handle, "reused"

    # 0b. A runtime under our configured name may already exist from an earlier run.
    #
    # Without this the second run of notebook 05 always failed:
    #     ConflictException: An agent with the specified name already exists.
    # AgentCore enforces unique runtime names, so the duplicate the triage endpoint used
    # to create silently is refused outright here. Reusing is both the fix and the right
    # behaviour: the runtime is already READY and already billing.
    #
    # Asked before the role resolution, the zip build and the upload, because none of that
    # work is needed when a runtime already exists.
    try:
        control = config.aws_client("bedrock-agentcore-control")
    except Exception as exc:  # noqa: BLE001  reason as data
        return False, handle, (f"creating bedrock-agentcore-control client failed: "
                               f"{type(exc).__name__}: {exc}"[:_REASON_LIMIT])

    existing, discover_reason, stale = _discover_agent_runtime(control, cfg, caps)
    if existing is not None and not stale:
        return True, existing, discover_reason
    if discover_reason.startswith("BLOCKED"):
        # The name is taken by a runtime we must not reuse (a failed or transient one).
        # Creating would hit ConflictException, so say what is in the way instead.
        return False, handle, discover_reason
    if existing is not None:
        # Stale: the runtime stays, its code is replaced below via update_agent_runtime.
        # Carry the handle so a failure between here and the update still records a
        # billable runtime for teardown.
        handle = existing

    # 1. Execution role. The repo's resolver (config.resolve_execution_role) never raises;
    # "" means nothing resolved -> return the reason as data for a local fallback (Req 8.3).
    try:
        role_arn = config.resolve_execution_role()
    except Exception as exc:  # noqa: BLE001  defensive: resolver documents it never raises
        return False, handle, f"resolve_execution_role failed: {type(exc).__name__}: {exc}"[:_REASON_LIMIT]
    if not role_arn:
        return False, handle, (
            "no execution role resolved (set DEMO_SM_EXEC_ROLE or run inside the SMUS "
            "project); falling back to local"
        )
    handle.role_arn = role_arn

    # 1b. Can AgentCore actually assume that role? Asked HERE, before the zip build and
    # the S3 upload, because create_agent_runtime answers it last: it rejects the role
    # only after both have happened, so the work is wasted and the message arrives after
    # a minute of building. The check returns "" when it cannot tell (no iam:GetRole, for
    # instance) so it can never block a deploy that would have worked.
    trust_reason = config.service_principal_missing_reason(
        role_arn, config.AGENTCORE_SERVICE_PRINCIPAL)
    if trust_reason:
        return False, handle, f"role cannot be assumed by AgentCore: {trust_reason}"

    # 2. Build the arm64 zip and upload it to S3. Each helper returns its reason as data.
    zip_path, build_reason = _build_arm64_zip(cfg, caps)
    if build_reason:
        return False, handle, f"arm64 zip build failed: {build_reason}"
    # `code_key` is the full object key ending in code.zip, which is what AgentCore's
    # confusingly-named S3Location `prefix` field wants. Named for what it is here so the
    # create call below cannot be misread as taking a directory.
    bucket, code_key, upload_reason = _upload_code_zip(cfg, zip_path)
    if upload_reason:
        return False, handle, f"code upload failed: {upload_reason}"
    handle.s3_bucket = bucket
    handle.s3_prefix = code_key

    # 3. Create the runtime, or UPDATE the stale one found at step 0b. The control client
    # was built there.
    artifact = {
        "codeConfiguration": {
            # `prefix` is the full object key, not the folder. See _upload_code_zip.
            "code": {"s3": {"bucket": bucket, "prefix": code_key}},
            "runtime": "PYTHON_3_13",
            # No `opentelemetry-instrument` wrapper: the guide's example includes it
            # only when the otel dependency is packaged, and this zip does not carry it.
            "entryPoint": ["agent.py"],
        }
    }
    env_vars = {
        # The fingerprint of the code being deployed, stamped on the runtime so a later
        # run can tell whether it is already serving this checkout. See _DIGEST_ENV.
        _DIGEST_ENV: _source_digest(caps),
        # `reinvent_demo.config` reads DEMO_MODE at IMPORT and defaults to local. Without
        # this the hosted agent comes up in local mode inside AWS, which is the one
        # mode confusion this demo cannot afford: the apps would answer from rule-based
        # stand-ins while the slide says the runtime is live.
        "DEMO_MODE": "aws",
        # The region the demo resolved, so the runtime's boto3 clients target the same
        # account resources rather than the container's ambient default.
        "AWS_REGION": config.AWS.region,
        "AWS_DEFAULT_REGION": config.AWS.region,
        # Importing reinvent_demo.config CREATES its state directories, and the runtime
        # unpacks the archive into a read-only /var/task. Without this the import died
        # with PermissionError on /var/task/.demo_state, the agent never bound its port,
        # and AgentCore reported "Runtime initialization time exceeded" -- which named the
        # symptom and hid the cause. /tmp is the writable path in the container.
        "DEMO_STATE_DIR": _RUNTIME_STATE_DIR,
        # Named for the reuse path in apps.setup_triage_endpoint, so any code in the
        # runtime that resolves the endpoint from config agrees with the shipped context.
        # DEMO_AWS_PROFILE is deliberately NOT passed: there is no profile in the
        # container, and setting it would break credential resolution from the role.
        "DEMO_QWEN_ENDPOINT_NAME": (
            (caps.triage_status.handle.get("endpoint_name") or "")
            if caps is not None and caps.triage_status is not None else ""),
    }
    env_vars = {k: v for k, v in env_vars.items() if v}

    # The runtime configuration, shared by create and update so the two cannot drift.
    #
    # Update used to pass only what the SDK marks required (agentRuntimeId,
    # agentRuntimeArtifact, roleArn) and the service refused it:
    #     ValidationException: NetworkConfiguration is required
    # The model's required-members list is narrower than what the service enforces, so
    # "what the SDK says is required" is not a safe basis for an update. Sending the same
    # configuration the create sends is, and it also means an update cannot silently reset
    # a setting that create had set.
    runtime_config: dict = {
        "agentRuntimeArtifact": artifact,
        "roleArn": role_arn,
        "networkConfiguration": {"networkMode": "PUBLIC"},
        "protocolConfiguration": {"serverProtocol": "HTTP"},
        "environmentVariables": env_vars,
    }

    # platformVersion is sent only when the installed botocore models it.
    #
    # The parameter is documented and optional on CreateAgentRuntime, but it is newer than
    # the SDK in this kernel: absent from botocore 1.42.87 AND 1.43.81, which also lack
    # allowedPorts and hooksConfiguration from the same API revision. botocore validates
    # input against its own model BEFORE sending, so an unmodelled parameter fails
    # client-side and the request never leaves the process:
    #     ParamValidationError: Unknown parameter in input: "platformVersion",
    #     must be one of: agentRuntimeName, agentRuntimeArtifact, roleArn, ...
    # which is a hard deploy failure for a parameter the API calls optional.
    #
    # Asking only when the SDK can express it keeps the deploy working on today's botocore
    # (the runtime gets the service default) and starts requesting V2 the moment an upgrade
    # makes it available. Either way the choice is recorded, because "we could not ask" and
    # "we asked and got it" must not look the same on a slide.
    # Inbound auth is included ONLY when configured (helper returns None otherwise).
    authorizer = _cognito_authorizer(cfg)
    if authorizer is not None:
        runtime_config["authorizerConfiguration"] = authorizer

    create_kwargs: dict = {"agentRuntimeName": cfg.orchestrator_runtime_name,
                           **runtime_config}
    sent_platform_version = _models_param(control, "CreateAgentRuntime", "platformVersion")
    if sent_platform_version:
        create_kwargs["platformVersion"] = _PLATFORM_VERSION

    # Update takes the same configuration keyed by id instead of name, filtered to what
    # this SDK models for UpdateAgentRuntime so a key the create path gains later cannot
    # fail the update client-side with ParamValidationError.
    update_kwargs: dict = {"agentRuntimeId": handle.agent_runtime_id}
    for key, value in runtime_config.items():
        if _models_param(control, "UpdateAgentRuntime", key):
            update_kwargs[key] = value

    updated_in_place = existing is not None
    if updated_in_place:
        # Replace the code on the runtime that already holds the name. Creating would hit
        # ConflictException, and deleting first would churn the arn the receipt records.
        # UpdateAgentRuntime requires agentRuntimeId, agentRuntimeArtifact and roleArn;
        # the rest of the configuration is left as it was deployed.
        try:
            resp = control.update_agent_runtime(**update_kwargs)
        except Exception as exc:  # noqa: BLE001  reason as data
            return False, handle, (f"update_agent_runtime failed: "
                                   f"{type(exc).__name__}: {exc}"[:_REASON_LIMIT])
    else:
        try:
            resp = control.create_agent_runtime(**create_kwargs)
        except Exception as exc:  # noqa: BLE001  reason as data
            return False, handle, (f"create_agent_runtime failed: "
                                   f"{type(exc).__name__}: {exc}"[:_REASON_LIMIT])

    handle.agent_runtime_id = resp.get("agentRuntimeId", "") or handle.agent_runtime_id
    handle.agent_runtime_arn = resp.get("agentRuntimeArn", "") or handle.agent_runtime_arn
    if not handle.agent_runtime_id:
        verb = "update_agent_runtime" if updated_in_place else "create_agent_runtime"
        return False, handle, f"{verb} returned no agentRuntimeId"

    # 4a. Poll until READY, failing on a *_FAILED suffix with the failureReason as data.
    status, poll_reason = _poll_runtime_ready(control, handle.agent_runtime_id)
    if status != "READY":
        return False, handle, f"runtime did not reach READY (status {status!r}): {poll_reason}"

    # 4b. platformVersion read-back, three-outcome (Req 5.3): "V2" ok; a different value is a
    # deployment failure; absent is only a warning (recorded, not a failure).
    #
    # The read-back only grades what we asked for. When the SDK could not express
    # platformVersion, the runtime is on the service default by definition, so treating a
    # mismatch as a deployment failure would fail the deploy for doing exactly what was
    # asked of it. That case is reported as a warning naming the SDK, which is the thing
    # to change.
    warn = ""
    try:
        rb = control.get_agent_runtime(agentRuntimeId=handle.agent_runtime_id)
    except Exception as exc:  # noqa: BLE001  reason as data
        return False, handle, f"platformVersion read-back failed: {type(exc).__name__}: {exc}"[:_REASON_LIMIT]
    platform_version = rb.get("platformVersion")
    if not sent_platform_version:
        import botocore  # lazy: only to name the version in the warning

        warn = (f"platformVersion was NOT requested: botocore {botocore.__version__} does "
                f"not model it on CreateAgentRuntime, so this runtime is on the service "
                f"default (read back as {platform_version!r}). Upgrade boto3/botocore to "
                f"request {_PLATFORM_VERSION} explicitly.")
    elif platform_version is None:
        warn = (f"platformVersion absent on read-back (requested {_PLATFORM_VERSION}); "
                f"recorded as a warning")
    elif platform_version != _PLATFORM_VERSION:
        return False, handle, (f"platformVersion read-back was {platform_version!r}, "
                               f"expected {_PLATFORM_VERSION!r}")

    # 5. Make sure the endpoint this demo invokes exists.
    #
    # AgentCore creates a `DEFAULT` endpoint with every runtime, and `invoke_orchestrator`
    # passes qualifier="DEFAULT". This step used to create a SECOND endpoint named
    # `default`, lowercase, which nothing ever invoked: listing the endpoints of the
    # runtime deployed from this code shows both `default` and `DEFAULT`, READY. So it is
    # checked rather than created, and created only if it is genuinely absent.
    endpoint_reason = ""
    try:
        existing = {e.get("name") for e in control.list_agent_runtime_endpoints(
            agentRuntimeId=handle.agent_runtime_id).get("runtimeEndpoints") or []}
    except Exception as exc:  # noqa: BLE001  reason as data; fall through to the create
        existing = set()
        endpoint_reason = (f"could not list endpoints ({type(exc).__name__}); attempted a "
                           f"create instead")
    if _INVOKE_QUALIFIER not in existing:
        try:
            control.create_agent_runtime_endpoint(
                agentRuntimeId=handle.agent_runtime_id, name=_INVOKE_QUALIFIER
            )
        except Exception as exc:  # noqa: BLE001  reason as data
            return False, handle, (f"create_agent_runtime_endpoint failed: "
                                   f"{type(exc).__name__}: {exc}"[:_REASON_LIMIT])
    handle.endpoint_name = _INVOKE_QUALIFIER

    verb = "updated in place" if updated_in_place else "deployed"
    notes = [n for n in (discover_reason if updated_in_place else "",
                         warn, endpoint_reason) if n]
    reason = f"{verb} ({'; '.join(notes)})" if notes else verb
    return True, handle, reason


# --- REAL invoke + trace capture (guard ON) ----------------------------------------------
#
# Data-plane half of the REAL path. `deploy_orchestrator` (above) created/reused the runtime;
# `invoke_orchestrator` sends ONE request to it and reads back both the routed answer and the
# genuine trace reference. Like the deploy half, every boto3 / json / uuid import is LAZY and
# AWS is reached only through `config.aws_client`, so importing this module in local mode makes
# no AWS call. The AWS layer may catch, but every caught failure is recorded AS DATA (operation
# + error type + message), never `except Exception: pass`.
#
# The confirmed-but-fragile InvokeAgentRuntime response shape is isolated to one helper
# (`_xray_trace_ref`) so a future SDK change touches a single place, the convention the design
# calls for (design §3.2).


def _decision_headline(route: str, tool_result: dict) -> tuple[str, list[tuple[str, str]]]:
    """The one thing the capability decided, as `(headline, [(label, text), ...])`.

    The result block was a flat key dump, so the refund answer read as

        refund_approved       False

    sitting fourth among six keys. The decision is the point of the beat and a reader
    should not have to translate a bare False, or hunt for it.

    An UNDETERMINED answer is its own outcome, never folded into the negative one. That is
    the demo's standing rule: an answer that cannot be read is a miss, and reporting it as
    a denial would turn an unreadable response into a confident decision.
    """
    def basis(*bits: str) -> str:
        return ", ".join(b for b in bits if b)

    if route == "refund":
        approved = tool_result.get("refund_approved")
        reason = str(tool_result.get("reason") or "").strip()
        cls = str(tool_result.get("return_class") or "")
        ver = str(tool_result.get("tool_snapshot_version") or "")
        how = str(tool_result.get("answer_how") or "")

        # Why that class produces that verdict, from the ONE rule the code applies.
        # `basis` previously named the class and stopped there, which told a reader what
        # the governed data said without saying what it implied. The rule comes from
        # config.REFUNDABLE_CLASS, the same constant the prompts state and the comparisons
        # use, so the printed explanation cannot disagree with the applied one.
        rule = ""
        if cls:
            if cls == config.REFUNDABLE_CLASS:
                rule = (f"policy approves only {config.REFUNDABLE_CLASS}, and the governed "
                        f"class IS {cls}")
            else:
                rule = (f"policy approves only {config.REFUNDABLE_CLASS}, and the governed "
                        f"class is {cls}")
        provenance = basis(
            f"read from governed source {ver}" if ver else "",
            f"answer read as '{how}'" if how else "")

        if approved is None:
            return "UNDETERMINED", [
                ("why", "the model's answer could not be read, so this counts as a miss "
                        "rather than a denial"),
                ("model said", reason or "(nothing readable)"),
                ("governed data", rule or "(no return class was recorded)"),
                ("basis", provenance)]
        return ("REFUND APPROVED" if approved else "REFUND DENIED"), [
            ("governed data", rule or "(no return class was recorded)"),
            ("model's words", reason or "(the model stated no reason; the JSON verdict "
                                        "alone is not one)"),
            ("basis", provenance)]

    if route == "catalog":
        eligible = tool_result.get("refund_eligible")
        cls = tool_result.get("return_class") or "(no class read)"
        provenance = basis(f"return class {cls}",
                           f"source version {tool_result.get('source_version') or '?'}",
                           f"answer read as '{tool_result['answer_how']}'"
                           if tool_result.get("answer_how") else "")
        if eligible is None:
            return "UNDETERMINED", [("why", "no verdict could be read from the retrieved "
                                            "passage"), ("basis", provenance)]
        return ("RETURNABLE" if eligible else "NOT RETURNABLE"), [("basis", provenance)]

    if route == "triage":
        ok, obj, why = consumers.parse_strict(str(tool_result.get("triage", "")))
        if ok and obj:
            return f"ROUTED TO {obj['queue']}", [
                ("basis", f"priority {obj['priority']}, citing {obj['policy_citation']}")]
        return "UNDETERMINED", [
            ("why", f"the triage answer did not satisfy the contract: {why}")]

    return "", []


def describe_route(result: RouteResult, request: dict | None = None, *,
                   width: int = 92) -> str:
    """The slide-18 walkthrough: the request, the path it took, and the answer.

    This exists because Step 11 printed arns, a session id and a reason, and never showed
    the request or the result. On the hosted path, the one the beat is about, the actual
    content of "one request, the right app, one truth" was the part left off screen.

    Reads only what is recorded. The per-route call and backend come from `ROUTE_PATH`,
    which is the same mapping the tool wrappers implement, so the path shown cannot drift
    from the path taken. Nothing is inferred about which capability SHOULD have answered.
    """
    import textwrap

    # 2 spaces + a 21-wide label + a separating space. The separator is explicit rather
    # than part of the field width because `tool_snapshot_version` is exactly 21
    # characters and ran straight into its own value.
    _LABEL = 21
    _INDENT = 2 + _LABEL + 1

    def wrap(label: str, text: str, lead: int = 2) -> list[str]:
        """One labelled line, wrapped. `lead` indents the whole entry.

        The label field absorbs the lead so the value column stays put: without that,
        indenting the raw-result block pushed `tool_snapshot_version`, which is exactly
        _LABEL characters wide, straight into its own value.
        """
        field = max(1, _LABEL - (lead - 2))
        body = textwrap.wrap(str(text), max(20, width - _INDENT)) or [""]
        pad = " " * _INDENT
        return ([f"{' ' * lead}{label:<{field}} {body[0]}"]
                + [f"{pad}{line}" for line in body[1:]])

    req = request or {}
    ticket = req.get("ticket") or {}
    trace = result.trace
    hosted = not getattr(trace, "synthetic", True)
    call, backend = ROUTE_PATH.get(result.route, ("", ""))

    out: list[str] = ["", "REQUEST"]
    out += wrap("prompt", req.get("prompt") or result.request)
    if ticket:
        out.append(f"  {'ticket':<21} {ticket.get('ticket_id', '?')}   product "
                   f"{ticket.get('product_id', '?')}"
                   + (f" ({ticket['product_name']})" if ticket.get("product_name") else ""))
        if ticket.get("channel") or ticket.get("intent"):
            out.append(f"  {'channel / intent':<21} {ticket.get('channel', '?')} / "
                       f"{ticket.get('intent', '?')}")
        if ticket.get("customer_tier"):
            out.append(f"  {'customer':<21} {ticket['customer_tier']}, contact "
                       f"#{ticket.get('repeat_contact_count', '?')}")
        if ticket.get("transcript"):
            out += wrap("transcript", ticket["transcript"])

    out += ["", "PATH TAKEN"]
    out.append("  1  orchestrator.route(request, caps)")
    if hosted:
        rid = (result.runtime.agent_runtime_id if result.runtime else "") or "(no id)"
        out.append(f"  2  hosted on AgentCore Runtime      {rid}")
        out.append(f"  3  supervisor chose a tool          {result.tool_name or '(none)'}"
                   f"   route={result.route}")
    else:
        out.append("  2  local supervisor (keyword rule)   no AWS call")
        out.append(f"  3  picked a capability              {result.tool_name or '(none)'}"
                   f"   route={result.route}")
    if call:
        out.append(f"  4  the tool called                  {call}")
        out.append(f"  5  which reached                    {backend}")
    else:
        out.append("  4  no capability was called         nothing ran")

    out += ["", "RESULT"]
    if result.tool_result:
        headline, details = _decision_headline(result.route, result.tool_result)
        if headline:
            out.append(f"  {'DECISION':<{_LABEL}} {headline}")
            for label, text in details:
                if text:
                    out += wrap(label, text)
            out.append("")
        out.append("  raw tool result")
        for key, value in result.tool_result.items():
            out += wrap(key, value, lead=4)
    else:
        out.append("  (empty: no capability produced a result)")

    out += ["", "TRACE"]
    out.append(f"  {'session':<21} {trace.runtime_session_id or '(empty)'}")
    out.append(f"  {'xray trace id':<21} {trace.xray_trace_id or '(empty)'}")
    out.append(f"  {'runtime':<21} {trace.agent_runtime_arn or '(empty)'}")
    out.append(f"  {'produced by':<21} "
               + ("a real AgentCore runtime" if hosted
                  else "the local supervisor (synthetic trace)"))
    return "\n".join(out)


def _runtime_log_group(runtime_id: str, endpoint_name: str) -> str:
    """The CloudWatch group AgentCore writes a runtime's stdout and stderr to.

    Confirmed against the live groups for a deployed runtime:
        /aws/bedrock-agentcore/runtimes/aim363_orchestrator-EXAMPLE123-DEFAULT
    """
    return f"/aws/bedrock-agentcore/runtimes/{runtime_id}-{endpoint_name or _INVOKE_QUALIFIER}"


def _runtime_log_tail(runtime_id: str, endpoint_name: str, *, lines: int = 15) -> str:
    """The tail of the runtime's own log, or a line saying why it could not be read.

    This exists because every hosted-agent failure in this demo's history was fully
    explained in CloudWatch within seconds, while the API returned

        RuntimeClientError: Runtime initialization time exceeded.
        Please make sure that initialization completes in 30s.

    for three unrelated causes in a row: the reinvent_demo package missing from the
    archive, the runtime context missing, and config's import-time mkdir hitting a
    read-only /var/task. Nothing was ever slow. The message names the symptom and hides
    the cause, so each one cost a full deploy cycle to identify by guessing. One
    get_log_events call turns that into the actual traceback.

    Diagnostics only: never raises, and every failure to read is returned as the text so
    an absent log is distinguishable from an empty one. A silent "" would read as "the
    agent logged nothing", which is itself a conclusion.
    """
    group = _runtime_log_group(runtime_id, endpoint_name)
    try:
        logs = config.aws_client("logs")
    except Exception as exc:  # noqa: BLE001  diagnostics; reason returned as the text
        return f"(could not create a logs client: {type(exc).__name__}: {exc})"

    try:
        streams = logs.describe_log_streams(
            logGroupName=group, orderBy="LastEventTime", descending=True, limit=1,
        ).get("logStreams") or []
    except Exception as exc:  # noqa: BLE001
        return (f"(could not list streams in {group}: {type(exc).__name__}: {exc}; "
                f"the execution role may lack logs:DescribeLogStreams)")
    if not streams:
        return (f"({group} has no log streams yet; the runtime may not have started, or "
                f"the execution role may lack permission to write there)")

    stream = streams[0].get("logStreamName", "")
    try:
        events = logs.get_log_events(
            logGroupName=group, logStreamName=stream, limit=lines, startFromHead=False,
        ).get("events") or []
    except Exception as exc:  # noqa: BLE001
        return f"(could not read {group}: {type(exc).__name__}: {exc})"
    if not events:
        return f"({group} stream {stream} is empty)"

    # AgentCore packs a whole traceback into one event with embedded tabs, so split on
    # those too. Keeps the last `lines` physical lines, which is where the exception is.
    out: list[str] = []
    for ev in events:
        for piece in str(ev.get("message", "")).replace("\t", "\n").splitlines():
            if piece.strip():
                out.append(piece.rstrip())
    tail = out[-lines:]
    return "\n".join([f"--- {group}", f"--- stream {stream}", *tail])


def _xray_id_from_traceparent(traceparent: str) -> str:
    """Convert a W3C `traceparent` to X-Ray trace id format, or "" if it is not one.

    The conversion is documented, not guessed:

        W3C trace ID 4efaaf4d1e8720b39541901950019ee5 should be formatted as
        1-4efaaf4d-1e8720b39541901950019ee5 when sending to X-Ray
        -- xray/latest/devguide/xray-api-sendingdata.html, "Generating trace IDs"

    A traceparent is `00-<32 hex trace-id>-<16 hex span-id>-<flags>`, so the trace-id is
    field 1 and splits 8 + 24. Anything that does not match that shape returns "", because
    a malformed id that merely looks plausible would deep-link a slide to nothing.
    """
    parts = str(traceparent or "").split("-")
    if len(parts) < 3:
        return ""
    raw = parts[1]
    if len(raw) != 32 or not all(c in "0123456789abcdefABCDEF" for c in raw):
        return ""
    return f"1-{raw[:8]}-{raw[8:]}"


def _xray_trace_ref(resp: dict, handle: RuntimeHandle | None = None,
                    ) -> tuple["demo_capture.TraceRef", str]:
    """Read the real trace reference out of an InvokeAgentRuntime response.

    CONFIRMED (boto3 1.43.81: InvokeAgentRuntime): the response carries `runtimeSessionId`,
    `traceId`, `traceParent`, `traceState` and `baggage` DIRECTLY, so the trace reference is
    read from the response, NOT fetched out-of-band from X-Ray. (Full spans go to CloudWatch
    GenAI Observability via OTEL; the slide artifact carries the ids that deep-link to them,
    keyed by `runtimeSessionId`.)

    Two corrections from a live invoke that routed successfully:

      * `agentRuntimeArn` is NOT a member of this response. Reading it off the response left
        the artifact's `agent_runtime_arn` empty on every successful hosted route, so it
        comes from the handle, which is where it is actually known.
      * The runtime populated `traceParent`, not `traceId`, so the reason read "no traceId
        on the invoke response" while the trace existed. `traceId` is still preferred; a
        `traceParent` is converted and the source is named, so a slide citing the id can
        say where it came from.

    Returns `(TraceRef(mode="aws", synthetic=False, ...), reason)`. With neither field
    usable, `xray_trace_id` stays `""` and the reason records why -- the routed answer is
    unaffected. This is the ONE place the response shape is read, so a future SDK change
    touches a single helper.
    """
    runtime_session_id = resp.get("runtimeSessionId", "") or ""
    trace_id = str(resp.get("traceId", "") or "")
    traceparent = str(resp.get("traceParent", "") or "")
    reason = ""
    if not trace_id and traceparent:
        trace_id = _xray_id_from_traceparent(traceparent)
        if trace_id:
            reason = (f"xray_trace_id derived from the W3C traceParent "
                      f"({traceparent}); no traceId on the response")
        else:
            reason = (f"traceParent {traceparent!r} is not a W3C trace context, so no "
                      f"xray_trace_id could be derived (answer unaffected)")
    elif not trace_id:
        reason = ("no traceId or traceParent on the invoke response; xray_trace_id left "
                  "empty (answer unaffected)")
    trace = demo_capture.TraceRef(
        mode="aws",
        synthetic=False,
        agent_runtime_arn=(handle.agent_runtime_arn if handle is not None else ""),
        runtime_session_id=runtime_session_id,
        xray_trace_id=trace_id,
        spans=[],
    )
    return trace, reason


def invoke_orchestrator(
    handle: RuntimeHandle, request: dict
) -> tuple[dict, "demo_capture.TraceRef", str]:
    """Invoke the hosted supervisor and capture the real trace reference. `[sample:invoke.py]`

    Returns a 3-tuple ``(tool_result, trace, reason)``, matching how `route`'s guard-on branch
    unpacks it (``tool_result, trace, invoke_reason = invoke_fn(handle, request)``) and then
    reads ``tool_result.get("route")`` to build the `RouteResult`.

    Steps (design §3.2):
      1. ``client = config.aws_client("bedrock-agentcore")`` (lazy session; no AWS in local mode);
      2. ``invoke_agent_runtime(agentRuntimeArn=handle.agent_runtime_arn, qualifier="DEFAULT",
         runtimeSessionId=f"aim363-{uuid4().hex}", payload=json.dumps(request).encode())``.
         The id needs 33 characters minimum; a bare ``uuid4().hex`` is 32 and is rejected
         client-side;
      3. the hosted agent's ``@app.entrypoint`` returns the routed capability's result as TEXT
         (a JSON string, ``resp["response"].read().decode("utf-8")``); parse it as JSON into
         ``tool_result``;
      4. ``_xray_trace_ref(resp)`` reads the AgentCore runtime/session + X-Ray trace id.

    Honesty / reason-as-data:
      * On a NON-JSON body: the reason is recorded as data, ``tool_result={}``, and the route is
        taken from the body if it carries a route token, else left absent so `route` sets
        ``cannot_route``. `route` reads ``tool_result.get("route")``, so when a route IS parsed
        it is placed in ``tool_result`` under the ``"route"`` key; otherwise ``{}`` is returned.
      * If the X-Ray trace id cannot be resolved, ``xray_trace_id=""`` and the reason notes it;
        the routed answer is unaffected.
      * If the invoke itself raises, returns ``({}, TraceRef(mode="aws", synthetic=False),
        reason)`` so `route`'s guard-on try/except records it and the fallback logic applies.
    ALL boto3 / json / uuid imports are lazy; never `except Exception: pass`.
    """
    import json
    import uuid

    # 1. Data-plane client. boto3 reaches AWS only through config.aws_client (lazy session).
    try:
        client = config.aws_client("bedrock-agentcore")
    except Exception as exc:  # noqa: BLE001  reason as data; never `except: pass`
        reason = f"creating bedrock-agentcore client failed: {type(exc).__name__}: {exc}"[:_REASON_LIMIT]
        return {}, demo_capture.TraceRef(mode="aws", synthetic=False), reason

    # 2. Invoke the runtime with ONE request, under a fresh session id.
    #
    # The id must be at least 33 characters. `uuid.uuid4().hex` is 32, one short, and the
    # call failed client-side on it:
    #     ParamValidationError: Invalid length for parameter runtimeSessionId,
    #     value: 32, valid min length: 33
    # Read off the SDK model, runtimeSessionId is min 33 / max 256 and carries
    # idempotencyToken, so botocore would invent one if it were omitted. It is supplied
    # explicitly instead because the session id is what deep-links the CloudWatch GenAI
    # Observability view, and a slide cannot cite an id the SDK made up out of sight.
    #
    # The demo prefix takes it to 39 characters and makes this demo's sessions findable
    # among any others in the account.
    session_id = f"aim363-{uuid.uuid4().hex}"
    try:
        resp = client.invoke_agent_runtime(
            agentRuntimeArn=handle.agent_runtime_arn,
            qualifier="DEFAULT",
            runtimeSessionId=session_id,
            payload=json.dumps(request).encode(),
        )
    except Exception as exc:  # noqa: BLE001  reason as data; route()'s guard-on branch records it
        reason = f"invoke_agent_runtime failed: {type(exc).__name__}: {exc}"[:_REASON_LIMIT]
        # Attach the runtime's own log. The API's message describes the symptom; the log
        # holds the cause, and reading it here is what stops the next failure costing a
        # deploy cycle to identify. Appended AFTER the truncation so a long AWS message
        # cannot squeeze the traceback out.
        tail = _runtime_log_tail(handle.agent_runtime_id, handle.endpoint_name)
        if tail:
            reason = f"{reason}\n{tail}"
        return {}, demo_capture.TraceRef(mode="aws", synthetic=False), reason

    # 3a. Read the real trace reference first; its reason (if any) is folded into the result
    # reason without affecting the routed answer (design §3.2: trace id not resolvable).
    trace, trace_reason = _xray_trace_ref(resp, handle)

    # 3b. Read the response body: the hosted agent returns the routed capability's result as
    # TEXT (a JSON string). A missing / unreadable blob is recorded as data, not raised.
    try:
        body = resp["response"].read().decode("utf-8")
    except Exception as exc:  # noqa: BLE001  reason as data
        body_reason = f"reading invoke response body failed: {type(exc).__name__}: {exc}"[:_REASON_LIMIT]
        reason = f"{body_reason}; {trace_reason}" if trace_reason else body_reason
        return {}, trace, reason

    # 4. Parse the body as JSON into tool_result. On non-JSON: reason as data, tool_result={},
    # and derive the route from the body if a route token is present, else leave it absent so
    # route() sets cannot_route. route() reads tool_result.get("route"), so a parsed route is
    # placed under the "route" key.
    try:
        parsed = json.loads(body)
    except Exception as exc:  # noqa: BLE001  non-JSON body recorded as data, never raised
        parse_reason = (
            f"invoke response body was not JSON ({type(exc).__name__}: {exc}); "
            f"tool_result set empty"
        )[:200]
        tool_result: dict = {}
        # Derive a route only if the raw body names exactly one known route token; otherwise
        # leave tool_result empty so route() falls back to cannot_route (never guess).
        matched = [r for r in ROUTES if r in body.lower()]
        if len(matched) == 1:
            tool_result = {"route": matched[0]}
        reason = f"{parse_reason}; {trace_reason}" if trace_reason else parse_reason
        return tool_result, trace, reason

    # A JSON object is the uniform tool_result; anything else (list / scalar) is wrapped under
    # a "value" key so tool_result stays a dict, and the shape is recorded as data.
    if isinstance(parsed, dict):
        tool_result = parsed
    else:
        tool_result = {"value": parsed}
        trace_reason = (
            f"invoke response JSON was {type(parsed).__name__}, not an object; "
            f"wrapped under 'value'; {trace_reason}"
        ).strip("; ")

    return tool_result, trace, trace_reason

# --- REAL teardown (guard ON) -------------------------------------------------------------
#
# Delete the deployed AgentCore runtime, dry-run by default. Mirrors `apps.teardown_chat_kb`
# and the `nbsrc/99_cleanup.py` `DRY_RUN = True` convention: the dry run lists what WOULD be
# deleted and changes nothing, so cleanup cannot cause an unintended deletion. Deletion order
# matters -- the endpoint is deleted before the runtime (the runtime owns the endpoint), the
# same dependency-order rule `teardown_chat_kb` follows. A reused runtime
# (`handle.reused is True`, set when `DEMO_ORCH_RUNTIME_ARN` pointed the demo at an existing
# runtime) is NEVER deleted (Req 7.3). Every individual delete failure is recorded AS DATA in
# the returned actions list, never raised (Req 7.4, 8.2); boto3 is reached only through
# `config.aws_client`, lazily, so importing this module in local mode makes no AWS call.


def teardown_orchestrator(handle: RuntimeHandle, *, dry_run: bool = True) -> dict:
    """Delete the AgentCore endpoint then the runtime, dry-run by default (design §6).

    Dry-run (the default, production-safety) lists what WOULD be deleted and changes nothing.
    With `dry_run=False` it deletes the endpoint FIRST and then the runtime (the runtime owns
    the endpoint, so order matters), calling `delete_agent_runtime_endpoint(agentRuntimeId=...,
    endpointName="default")` then `delete_agent_runtime(agentRuntimeId=...)` `[boto3 1.43.98]`.

    A reused runtime (`handle.reused is True`) is NEVER deleted -- no endpoint, no runtime --
    and the returned actions record the skip as data (Req 7.3). Each individual delete is
    wrapped so a failure is recorded AS DATA in the returned actions, never raised (Req 7.4,
    8.2; never `except Exception: pass`). Returns `{"dry_run": bool, "actions": [...]}`,
    matching `apps.teardown_chat_kb`'s return shape. boto3 is reached only through
    `config.aws_client`, lazily, so importing this module in local mode makes no AWS call.
    """
    actions: list[dict] = []

    # Never delete a reused runtime: record the skip as data and return (no AWS call).
    if handle.reused:
        actions.append({
            "skipped": "runtime",
            "id": handle.agent_runtime_arn or handle.agent_runtime_id,
            "reason": "skipped (reused): DEMO_ORCH_RUNTIME_ARN pointed at an existing runtime",
        })
        return {"dry_run": dry_run, "actions": actions}

    runtime_id = handle.agent_runtime_id
    endpoint_name = handle.endpoint_name or "default"

    def do(kind: str, ident: str | None, fn):
        """Record one delete action: list it on a dry run; otherwise run it and record the
        outcome (deleted / error) as data. A failure is recorded, never raised."""
        if not ident:
            return
        if dry_run:
            actions.append({"would_delete": kind, "id": ident})
            return
        try:
            fn()
            actions.append({"deleted": kind, "id": ident})
        except Exception as exc:  # noqa: BLE001  reason recorded as data; never raised
            actions.append({"error": kind, "id": ident,
                            "reason": f"{type(exc).__name__}: {exc}"[:160]})

    control = None
    if not dry_run:
        control = config.aws_client("bedrock-agentcore-control")  # lazy: no boto3 in local mode

    # Endpoint first (the runtime owns it), then the runtime.
    do("agent_runtime_endpoint", runtime_id,
       lambda: control.delete_agent_runtime_endpoint(
           agentRuntimeId=runtime_id, endpointName=endpoint_name))
    do("agent_runtime", runtime_id,
       lambda: control.delete_agent_runtime(agentRuntimeId=runtime_id))

    return {"dry_run": dry_run, "actions": actions}
