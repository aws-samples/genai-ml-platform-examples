"""Hosted Strands supervisor — the AgentCore Runtime zip entrypoint (slide 18).

This is the REAL-path twin of `reinvent_demo.orchestrator.LocalSupervisor`: a Strands
`Agent` (the Agents-as-Tools pattern) that reads ONE request and calls EXACTLY ONE of the
three capabilities that already exist in `reinvent_demo/apps.py`. The structure follows the
official awslabs sample verbatim, so the shapes here are copied, not invented:

    github.com/awslabs/agentcore-samples/01-features/02-host-your-agent/01-runtime/
    01-hosting-agents/01-http-protocol/01-strands-bedrock/agent.py          [sample:agent.py]

This module ONLY runs inside the deployed runtime zip, where `strands` and
`bedrock_agentcore` are installed (see `requirements.txt` in this directory). Module-scope
imports of those SDKs are therefore fine HERE. It MUST NOT be imported at `reinvent_demo`
package import time: `reinvent_demo/__init__.py` and `reinvent_demo/orchestrator.py` do not
import `orchestrator_runtime.agent` at module scope, and keeping it that way is what lets the
local path stay boto3/strands-free at import.

INVARIANT (Req 2.5 — one tool body, cannot drift): each `@tool` wrapper below calls the SAME
`apps.py` capability with the SAME argument mapping as the matching wrapper in
`reinvent_demo/orchestrator.py`:

    orchestrator.catalog_lookup -> apps.chat_answer_kb(product_id, question, chat_status)
    orchestrator.triage_ticket  -> apps.triage_classify_qwen(ticket, indexed, policy_index,
                                      triage_status); its str result wrapped as {"triage": text}
    orchestrator.decide_refund  -> apps.refund_decide_tooluse(ticket, products_v2, policy_text)

Local and hosted routing therefore cannot diverge. The one structural difference is where the
inputs come from: a Strands `@tool` receives model-supplied arguments (scalars/dicts), NOT a
`Capabilities` object. So inside the runtime the request fields (`product_id`, `question`,
`ticket`) arrive as tool arguments, while the capability's non-request inputs (the resolved
chat/triage `BackendStatus` handles, the governed v2 product dict, policy text/index, indexed
products) come from the runtime context assembled at deploy time. Wiring that context into the
packaged zip is the REAL deploy path's job (task 7); this module reads it from one
`_RUNTIME_CONTEXT` object so the mapping to `apps.py` above stays byte-for-byte identical to
`orchestrator.py` by design.
"""

from __future__ import annotations

# These SDKs exist only in the deployed arm64 zip (requirements.txt). Importing this module
# locally without them installed is EXPECTED to fail — it is never imported in local mode.
import json

from bedrock_agentcore.runtime import BedrockAgentCoreApp  # [sample:agent.py]
from strands import Agent, tool  # [sample:agent.py]
from strands.models import BedrockModel  # [sample:agent.py]

from reinvent_demo import apps, config


# --- Runtime context: the non-request capability inputs, same objects as `Capabilities` -----
#
# In the LOCAL path these live on `orchestrator.Capabilities`, built by the notebook. Inside the
# hosted runtime there is no caps object, so the deploy writes `runtime_context.json` into the
# deployment archive and this module loads it. Holding it in one place keeps the @tool bodies
# below a byte-for-byte mirror of orchestrator.py's apps mapping. Keys mirror the fields of
# orchestrator.Capabilities: chat_status, triage_status, products_v2, policy_text,
# policy_index, indexed_products.
#
# This used to be an empty dict with a comment saying the deploy path would populate it.
# Nothing did, so the supervisor routed correctly and then every tool it routed to raised
# KeyError on its first capability read.
_CONTEXT_FILE = "runtime_context.json"

_RUNTIME_CONTEXT: dict = {}
_CONTEXT_ERROR: str = ""


def _load_context() -> tuple[dict, str]:
    """Read the packaged capability inputs. Returns `(context, error)`.

    An error is returned as DATA rather than raised, so a missing or malformed context
    file produces a diagnosable message from the entrypoint instead of an import crash
    that AgentCore can only report as "Runtime initialization time exceeded".

    The two BackendStatus objects are reconstructed from the recorded ids. The apps' setup
    functions are deliberately never invoked from here: they CREATE resources, and a
    hosted agent that provisions a knowledge base on startup bills on startup. The reads
    those app functions actually perform are `status.handle["knowledge_base_id"]` and
    `status.handle["endpoint_name"]`, which is all a literal needs to carry.

    tests/test_runtime_context.py greps this file for those setup function names, so keep
    the prose above free of them.
    """
    import json
    import pathlib

    path = pathlib.Path(__file__).resolve().parent / _CONTEXT_FILE
    if not path.is_file():
        return {}, f"{_CONTEXT_FILE} is not in the deployment archive (looked in {path.parent})"
    try:
        raw = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        return {}, f"{_CONTEXT_FILE} could not be read: {type(exc).__name__}: {exc}"

    products = raw.get("products_v2") or {}
    kb_id = str(raw.get("knowledge_base_id", "") or "")
    endpoint = str(raw.get("triage_endpoint_name", "") or "")

    # available=False carries the reason, and the app functions' own fallbacks apply, so a
    # missing id degrades one tool instead of breaking the agent.
    chat_status = apps.BackendStatus(
        name="chat", available=bool(kb_id),
        reason="" if kb_id else f"no knowledge_base_id in {_CONTEXT_FILE}",
        handle={"knowledge_base_id": kb_id} if kb_id else {})
    triage_status = apps.BackendStatus(
        name="triage", available=bool(endpoint),
        reason="" if endpoint else f"no triage_endpoint_name in {_CONTEXT_FILE}",
        handle={"endpoint_name": endpoint, "reused": True} if endpoint else {})

    return {
        "chat_status": chat_status,
        "triage_status": triage_status,
        "products_v2": products,
        # The notebook passes the same dict for both, by design: the governed product IS
        # what the triage model is shown.
        "indexed_products": products,
        "policy_text": str(raw.get("policy_text", "") or ""),
        "policy_index": str(raw.get("policy_index", "") or ""),
    }, ""


_RUNTIME_CONTEXT, _CONTEXT_ERROR = _load_context()


def _ctx(key: str):
    """Read one resolved capability input from the context packaged at deploy time.

    Raises KeyError (surfaced to the invoke caller) if the deploy did not populate `key` --
    never defaults a capability input from ground truth.
    """
    if _CONTEXT_ERROR:
        raise KeyError(f"runtime context unavailable: {_CONTEXT_ERROR}")
    return _RUNTIME_CONTEXT[key]


# --- @tool wrappers: the ONLY integration point with the three existing capabilities --------
#
# Bodies kept identical to reinvent_demo.orchestrator.catalog_lookup / triage_ticket /
# decide_refund (Req 2.5). The docstring on each is the Strands tool contract the model reads
# to choose a tool. [sample:agent.py]


# --- What the entrypoint returns ----------------------------------------------------------
#
# The local supervisor returns a RouteResult carrying route, tool_name and the tool's dict.
# This entrypoint used to return `result.message["content"][0]["text"]`, the agent's final
# PROSE, which AgentCore then JSON-encoded as a string. The invoke path parsed it, found a
# str rather than an object, wrapped it under 'value', and `route()` read no "route" key:
#
#     invoke response JSON was str, not an object; wrapped under 'value'
#     route: cannot_route
#
# The runtime was working. The two paths simply did not agree on a shape. So the envelope
# below is the contract, and `invoke_orchestrator` reads exactly these keys:
#
#     {"route": str, "tool_name": str, "tool_result": dict, "agent_text": str}
#
# Which tool ran is recorded by the tools themselves rather than inferred from the model's
# text or from Strands internals: the tool bodies are the only place that knows for
# certain, and a router that guesses its own route from prose is a router that can be wrong
# about what it just did.
_LAST_TOOL: dict = {}

# The payload being served right now, so a tool can fall back to the request's own fields.
#
# The entrypoint used to pass `payload.get("prompt")` and nothing else, so the model saw
# "Can I get a refund for ticket T-100001?" with no ticket data anywhere. decide_refund
# takes a ticket dict, the model had none to pass, and it correctly declined:
#
#     the supervisor called no tool
#
# Two changes fix that together. The prompt now carries the request's structured fields so
# the model CAN pass them, which is what the module docstring describes. And the tools fall
# back to these fields when the model supplies none, because the supervisor's job is
# choosing the capability, not transcribing a ten-field dict without typos. The local
# supervisor reads the ticket straight off the request for exactly that reason.
_REQUEST: dict = {}


# Every tool call made while serving the current request, in order.
#
# _LAST_TOOL alone was not enough. It is cleared on each call, so a supervisor that called
# TWO tools would report only the second: the artifact would say route=refund while the
# catalog app had also run, billed a model call, and possibly disagreed. The prompt asks
# for exactly one tool and the live runs have each made exactly one, but "the model was
# told to" is not evidence, and a slide claiming one app answered has to be able to show
# that only one did.
_TOOL_CALLS: list = []


def _record(route: str, tool_name: str, result: dict) -> dict:
    """Note which capability answered, and pass its result through unchanged."""
    _TOOL_CALLS.append(tool_name)
    _LAST_TOOL.clear()
    _LAST_TOOL.update({"route": route, "tool_name": tool_name, "tool_result": result})
    return result


def _ticket_arg(ticket: dict | None) -> dict:
    """The ticket to act on: the model's argument if usable, else the request's own."""
    if isinstance(ticket, dict) and ticket.get("product_id"):
        return ticket
    return _REQUEST.get("ticket") or {}


def _product_arg(product_id: str | None) -> str:
    """The product to act on: the model's argument if given, else the request's own."""
    if product_id:
        return str(product_id)
    req_ticket = _REQUEST.get("ticket") or {}
    return str(_REQUEST.get("product_id") or req_ticket.get("product_id") or "")


@tool
def catalog_lookup(product_id: str = "", question: str = "") -> dict:
    """Answer a product return-eligibility question from the governed catalog (managed KB)."""
    # Mapping identical to orchestrator.catalog_lookup:
    #   apps.chat_answer_kb(product_id, question, caps.chat_status)
    answer, _usage = apps.chat_answer_kb(
        _product_arg(product_id),
        question or _REQUEST.get("prompt") or "Can I return this item?",
        _ctx("chat_status"))
    return _record("catalog", "catalog_lookup", answer)


@tool
def triage_ticket(ticket: dict | None = None) -> dict:
    """Classify a support ticket into a queue and priority with a policy citation."""
    # Mapping identical to orchestrator.triage_ticket:
    #   indexed = caps.indexed_products.get(ticket["product_id"], {})
    #   text, _ = apps.triage_classify_qwen(ticket, indexed, caps.policy_index, caps.triage_status)
    #   return {"triage": text}  # wrap the str so the result shape is uniform across all tools
    ticket = _ticket_arg(ticket)
    indexed = _ctx("indexed_products").get(ticket.get("product_id", ""), {})
    text, _usage = apps.triage_classify_qwen(
        ticket, indexed, _ctx("policy_index"), _ctx("triage_status")
    )
    return _record("triage", "triage_ticket", {"triage": text})


@tool
def decide_refund(ticket: dict | None = None) -> dict:
    """Decide whether a refund is approved by reading the governed return class via tool use."""
    # Mapping identical to orchestrator.decide_refund:
    #   apps.refund_decide_tooluse(ticket, caps.products_v2, caps.policy_text)
    decision, _usage = apps.refund_decide_tooluse(
        _ticket_arg(ticket), _ctx("products_v2"), _ctx("policy_text")
    )
    return _record("refund", "decide_refund", decision)


# --- The supervisor: one Agent, three tools, one routing prompt ---------------------------
#
# Agents-as-Tools: the Agent decides which single tool answers the request and returns that
# tool's result verbatim. Model id defaults to the repo's Bedrock inference profile
# (config.AWS.bedrock_model_id, e.g. us.amazon.nova-lite-v1:0) so the supervisor uses the
# account's already-enabled model. [sample:agent.py], design §3.3.

SUPERVISOR_PROMPT = (
    "You are AnyCompany's request router. Read ONE request and call EXACTLY ONE tool: "
    "catalog_lookup for product return-eligibility questions, triage_ticket to classify a "
    "support ticket, decide_refund to approve or deny a refund. Do not answer from your own "
    "knowledge; the tool result is the answer. If no tool fits, say so plainly."
)

agent = Agent(
    model=BedrockModel(model_id=config.AWS.bedrock_model_id),
    tools=[catalog_lookup, triage_ticket, decide_refund],
    system_prompt=SUPERVISOR_PROMPT,
)

def _prompt_for(payload) -> str:
    """The customer's message, plus the structured fields a tool argument needs.

    `agent(payload.get("prompt"))` sent the message alone, so the model was asked to call
    `decide_refund(ticket=...)` having never been shown a ticket. It declined, which was
    the right answer to the question it was actually asked.

    The fields are appended as labelled JSON rather than prose so the model can copy them
    into a tool call verbatim. `_ticket_arg` covers the case where it does not bother.
    """
    if not isinstance(payload, dict):
        return str(payload or "")
    message = str(payload.get("prompt") or "")
    fields = {k: payload[k] for k in ("product_id", "ticket") if payload.get(k)}
    if not fields:
        return message
    return (f"{message}\n\nREQUEST DATA (pass these to the tool you choose)\n"
            f"{json.dumps(fields, default=str)}")


app = BedrockAgentCoreApp()  # [sample:agent.py]


@app.entrypoint  # [sample:agent.py]
def route_request(payload):
    """AgentCore Runtime entrypoint: route ONE request and return the tool result text.

    Returns the agent's final message text (`result.message["content"][0]["text"]`), which the
    REAL invoke path parses back into the routed capability's dict. [sample:agent.py]

    A context that failed to load is reported HERE as a readable message rather than left
    to surface as a KeyError from inside whichever tool happened to be chosen first. The
    invoke path treats a non-JSON body as unreadable and records it as the reason, so this
    reaches the notebook as text an operator can act on.
    """
    if _CONTEXT_ERROR:
        return {
            "route": "cannot_route",
            "tool_name": "",
            "tool_result": {},
            "reason": f"runtime context unavailable: {_CONTEXT_ERROR}",
        }

    _LAST_TOOL.clear()
    _TOOL_CALLS.clear()
    _REQUEST.clear()
    _REQUEST.update(payload if isinstance(payload, dict) else {})
    result = agent(_prompt_for(payload))
    agent_text = ""
    try:
        agent_text = result.message["content"][0]["text"]
    except (KeyError, IndexError, TypeError) as exc:
        agent_text = f"(could not read the agent's final text: {type(exc).__name__}: {exc})"

    if not _LAST_TOOL:
        # The supervisor answered without calling a tool. That is a real routing outcome,
        # not an error, and it must not be dressed up as one: the prose is returned so the
        # notebook can show what the model said instead of routing.
        return {
            "route": "cannot_route",
            "tool_name": "",
            "tool_result": {},
            "tool_calls": [],
            "reason": "the supervisor called no tool",
            "agent_text": agent_text,
        }

    # Every tool the supervisor called, so one-tool routing is shown rather than assumed.
    # The prompt asks for exactly one and the live runs have each made exactly one, but
    # "the model was told to" is not evidence. More than one is reported as data: the
    # answer is still the LAST tool's, which is what the agent returned, and the reason
    # says the slide's "one request, the right app" claim did not hold for this request.
    calls = list(_TOOL_CALLS)
    envelope = {**_LAST_TOOL, "tool_calls": calls, "agent_text": agent_text}
    if len(calls) > 1:
        envelope["reason"] = (
            f"the supervisor called {len(calls)} tools ({', '.join(calls)}); the answer "
            f"is the last one's. Exactly one was expected")

    # A dict, NOT json.dumps of one. AgentCore JSON-encodes whatever the entrypoint
    # returns, so returning a string here produces a JSON string containing JSON, which is
    # how the previous version ended up wrapped under 'value'.
    return envelope


if __name__ == "__main__":
    app.run()  # [sample:agent.py]
