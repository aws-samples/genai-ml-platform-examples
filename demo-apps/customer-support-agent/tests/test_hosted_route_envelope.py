"""Test: the hosted agent and the local supervisor agree on a shape.

Credential-free and dependency-free. Run with:

    ./.venv/bin/python -m tests.test_hosted_route_envelope

The runtime finally answered, and the result was still cannot_route:

    runtime_session  : aim363-cacc06970af543cdafb7564e5f06b3b1
    route            : cannot_route
    reason           : invoke response JSON was str, not an object; wrapped under 'value'

Nothing was broken. The entrypoint returned `result.message["content"][0]["text"]`, the
agent's final PROSE, which AgentCore JSON-encoded as a string. The invoke path parsed it,
found a str rather than an object, wrapped it under 'value', and route() read no "route"
key. The two paths simply never agreed on a shape, and the prose would not have carried a
route even if it had parsed.

The entrypoint now returns an envelope:

    {"route": str, "tool_name": str, "tool_result": dict, "agent_text": str}

Two properties this module defends:

  * Which tool ran is recorded by the TOOLS, not inferred from the model's text. A router
    that guesses its own route from prose can be wrong about what it just did.
  * A hosted RouteResult is structurally identical to a local one, so the slide-18
    artifact does not depend on which path produced it.
"""

from __future__ import annotations

import os
import pathlib
import shutil
import sys
import tempfile
import types

os.environ.setdefault("DEMO_MODE", "local")
_TMP = pathlib.Path(tempfile.mkdtemp(prefix="aim363-envelope-test-"))
os.environ["DEMO_STATE_DIR"] = str(_TMP)

from reinvent_demo import apps, config, demo_capture, orchestrator, source  # noqa: E402

FAILURES: list[str] = []
CHECKS = 0


def check(cond: bool, msg: str) -> None:
    global CHECKS
    CHECKS += 1
    if cond:
        print(f"  ok    {msg}")
    else:
        FAILURES.append(msg)
        print(f"  FAIL  {msg}")


# --- the local path, for comparison -------------------------------------------------------

def _caps():
    v2 = source.generate(config.DATA_VERSION_AFTER)
    products = {p["product_id"]: p for p in v2.products}
    return orchestrator.Capabilities(
        chat_status=None, triage_status=None, products_v2=products,
        policy_text=source._policy_text(v2.policies[0]),
        policy_index=source.policy_index(v2), indexed_products=products), products


def _request(products):
    pid = next(iter(products))
    return {"prompt": "I want a refund for ticket T-1",
            "ticket": {"ticket_id": "T-1", "product_id": pid,
                       "transcript": "refund please", "customer_tier": "standard",
                       "repeat_contact_count": 0},
            "product_id": pid}


# --- the hosted path, with the SDKs stubbed ----------------------------------------------

def _stub_sdks(tool_to_call: str | None):
    """Stub bedrock_agentcore and strands; the fake Agent calls one tool."""
    for name in ("bedrock_agentcore", "bedrock_agentcore.runtime", "strands",
                 "strands.models"):
        sys.modules.pop(name, None)

    bac = types.ModuleType("bedrock_agentcore")
    rt = types.ModuleType("bedrock_agentcore.runtime")

    class _App:
        def entrypoint(self, fn):
            return fn

    rt.BedrockAgentCoreApp = _App
    bac.runtime = rt
    sys.modules["bedrock_agentcore"] = bac
    sys.modules["bedrock_agentcore.runtime"] = rt

    strands = types.ModuleType("strands")
    models = types.ModuleType("strands.models")
    registry: dict = {}

    class _Agent:
        def __init__(self, **kw):
            self.tools = {t.__name__: t for t in kw.get("tools", [])}
            registry.update(self.tools)

        def __call__(self, prompt):
            if tool_to_call:
                fn = self.tools[tool_to_call]
                if tool_to_call == "catalog_lookup":
                    fn(product_id="P-10000", question="can I return it?")
                else:
                    fn({"ticket_id": "T-1", "product_id": "P-10000",
                        "transcript": "refund please", "customer_tier": "standard",
                        "repeat_contact_count": 0})
            return types.SimpleNamespace(
                message={"content": [{"text": "I used a tool." if tool_to_call
                                     else "I cannot help with that."}]})

    strands.Agent = _Agent
    strands.tool = lambda fn: fn
    models.BedrockModel = lambda **kw: kw
    strands.models = models
    sys.modules["strands"] = strands
    sys.modules["strands.models"] = models


def _stub_apps():
    """Replace the three app seams with canned answers.

    Required, not merely tidy: `triage_classify_qwen` invokes a SageMaker endpoint
    unconditionally, so an earlier version of this module reached the ambient AWS account
    and failed with "Endpoint ep-1 of account 111122223333 not found". A test for a
    routing contract must not call AWS. The stubs still prove the tool bodies call the
    right app function, because a stub that is not called records nothing.
    """
    saved = {name: getattr(apps, name) for name in
             ("chat_answer_kb", "triage_classify_qwen", "refund_decide_tooluse")}
    calls: list[str] = []

    def chat(product_id, question, status, *a, **kw):
        calls.append("chat_answer_kb")
        return {"product_id": product_id, "return_class": "final_sale",
                "refund_eligible": False, "answer_how": "json",
                "message": "", "source_version": "v2"}, None

    def triage(ticket, indexed, policy_index, status, *a, **kw):
        calls.append("triage_classify_qwen")
        return '{"queue": "returns_final_sale", "priority": "P2", ' \
               '"policy_citation": "RP-2026-01#1.1"}', None

    def refund(ticket, products_v2, policy_text, *a, **kw):
        calls.append("refund_decide_tooluse")
        # Mirrors the real contract, return_class included: the decision has to carry
        # the governed class it rests on, and this stub standing in for a version without
        # it is how the shape check below would silently pass.
        return {"ticket_id": ticket.get("ticket_id"), "product_id": ticket.get("product_id"),
                "refund_approved": False, "answer_how": "json", "reason": "final sale",
                "return_class": "final_sale", "tool_snapshot_version": "v2"}, None

    apps.chat_answer_kb = chat
    apps.triage_classify_qwen = triage
    apps.refund_decide_tooluse = refund
    return saved, calls


def _restore_apps(saved):
    for name, fn in saved.items():
        setattr(apps, name, fn)


def _load_agent(tool_to_call: str | None, *, context: bool = True):
    _stub_sdks(tool_to_call)
    stage = pathlib.Path(tempfile.mkdtemp(prefix="agent-", dir=_TMP))
    shutil.copy2("reinvent_demo/orchestrator_runtime/agent.py", stage / "agent.py")
    if context:
        caps, _ = _caps()
        caps.chat_status = apps.BackendStatus(name="chat", available=True,
                                              handle={"knowledge_base_id": "KB1"})
        caps.triage_status = apps.BackendStatus(name="triage", available=True,
                                                handle={"endpoint_name": "ep-1"})
        (stage / orchestrator._CONTEXT_FILE).write_text(
            orchestrator._runtime_context_blob(caps))
    sys.path.insert(0, str(stage))
    sys.modules.pop("agent", None)
    try:
        import importlib
        return importlib.import_module("agent")
    finally:
        sys.path.remove(str(stage))
        sys.modules.pop("agent", None)


# --------------------------------------------------------------------------

def _call_agent(tool_to_call: str | None, prompt: str, *, context: bool = True):
    """Load the agent with the app seams stubbed and invoke the entrypoint once."""
    saved, calls = _stub_apps()
    try:
        mod = _load_agent(tool_to_call, context=context)
        return mod.route_request({"prompt": prompt}), calls
    finally:
        _restore_apps(saved)



def test_entrypoint_returns_a_dict_not_a_json_string() -> None:
    """AgentCore encodes the return value; a str becomes JSON-inside-JSON."""
    out, _ = _call_agent("decide_refund", "refund for T-1")
    check(isinstance(out, dict), f"the entrypoint returns a dict (got {type(out).__name__})")
    src = pathlib.Path("reinvent_demo/orchestrator_runtime/agent.py").read_text()
    check("return json.dumps(" not in src,
          "and never json.dumps its return value, which would double-encode")


def test_envelope_carries_the_contract_keys() -> None:
    out, _ = _call_agent("decide_refund", "refund for T-1")
    for key in ("route", "tool_name", "tool_result", "agent_text"):
        check(key in out, f"the envelope carries {key!r}")
    check(out["route"] == "refund", f"the route is the tool's own ({out['route']})")
    check(out["tool_name"] == "decide_refund", "and so is the tool name")
    check(isinstance(out["tool_result"], dict) and "refund_approved" in out["tool_result"],
          "the tool result is nested, unchanged")


def test_route_comes_from_the_tool_not_the_prose() -> None:
    """The model's text says nothing useful; the route must still be right."""
    for tool, expected in (("decide_refund", "refund"),
                           ("triage_ticket", "triage"),
                           ("catalog_lookup", "catalog")):
        out, calls = _call_agent(tool, "anything")
        check(calls, f"{tool} actually called its app function ({calls})")
        check(out["route"] == expected,
              f"{tool} reports route={expected} (got {out['route']})")
        check(out["agent_text"] == "I used a tool.",
              "while the prose is carried separately, not parsed for a route")


def test_the_prompt_carries_the_request_data() -> None:
    """The model cannot pass a ticket it was never shown.

    `agent(payload.get("prompt"))` sent the message alone, so the supervisor was asked to
    call decide_refund(ticket=...) having seen no ticket, and declined:

        the supervisor called no tool

    which was the right answer to the question it was actually asked.
    """
    import importlib

    agent_mod = importlib.import_module("reinvent_demo.orchestrator_runtime")  # noqa: F401
    src = pathlib.Path("reinvent_demo/orchestrator_runtime/agent.py").read_text()
    check("agent(_prompt_for(payload))" in src,
          "the entrypoint builds a prompt rather than passing payload['prompt'] alone")
    check("REQUEST DATA" in src, "and labels the structured fields for the model")

    # Exercise the builder directly: it is a pure function of the payload.
    saved, _ = _stub_apps()
    try:
        mod = _load_agent("decide_refund")
    finally:
        _restore_apps(saved)
    ticket = {"ticket_id": "T-9", "product_id": "P-1", "transcript": "refund please"}
    built = mod._prompt_for({"prompt": "Can I get a refund for T-9?",
                             "ticket": ticket, "product_id": "P-1"})
    check("Can I get a refund for T-9?" in built, "the customer's message is kept verbatim")
    check('"ticket_id": "T-9"' in built, "the ticket is included as JSON the model can copy")
    check('"product_id": "P-1"' in built, "and the product id")
    check(mod._prompt_for({"prompt": "hello"}) == "hello",
          "a payload with no structured fields is passed through unchanged")
    check(mod._prompt_for("just a string") == "just a string",
          "and a non-dict payload does not raise")


def test_a_tool_called_with_no_arguments_still_routes() -> None:
    """The supervisor's job is choosing the capability, not transcribing a dict.

    A ten-field ticket copied by a model is a typo waiting to happen, and the local
    supervisor reads the ticket straight off the request for exactly that reason.
    """
    saved, calls = _stub_apps()
    try:
        _stub_sdks("decide_refund")
        # Re-stub the fake Agent to call the tool with NO arguments.
        import types as _t
        strands = sys.modules["strands"]

        class _NoArgAgent:
            def __init__(self, **kw):
                self.tools = {t.__name__: t for t in kw.get("tools", [])}

            def __call__(self, prompt):
                self.tools["decide_refund"]()
                return _t.SimpleNamespace(message={"content": [{"text": "done"}]})

        strands.Agent = _NoArgAgent
        stage = pathlib.Path(tempfile.mkdtemp(prefix="agent-noarg-", dir=_TMP))
        shutil.copy2("reinvent_demo/orchestrator_runtime/agent.py", stage / "agent.py")
        caps, _ = _caps()
        caps.chat_status = apps.BackendStatus(name="chat", available=True,
                                              handle={"knowledge_base_id": "KB1"})
        caps.triage_status = apps.BackendStatus(name="triage", available=True,
                                                handle={"endpoint_name": "ep-1"})
        (stage / orchestrator._CONTEXT_FILE).write_text(
            orchestrator._runtime_context_blob(caps))
        sys.path.insert(0, str(stage))
        sys.modules.pop("agent", None)
        try:
            import importlib
            mod = importlib.import_module("agent")
        finally:
            sys.path.remove(str(stage))
            sys.modules.pop("agent", None)

        ticket = {"ticket_id": "T-77", "product_id": "P-10000", "transcript": "refund"}
        out = mod.route_request({"prompt": "refund please", "ticket": ticket,
                                 "product_id": "P-10000"})
    finally:
        _restore_apps(saved)

    check(out["route"] == "refund", "a no-argument call still routes to refund")
    check(out["tool_result"].get("ticket_id") == "T-77",
          f"and acts on the REQUEST's ticket ({out['tool_result'].get('ticket_id')})")
    check(calls == ["refund_decide_tooluse"], f"via the right app function ({calls})")


def test_model_supplied_argument_wins_over_the_request() -> None:
    """The fallback must not override a model that did supply a usable ticket."""
    saved, _ = _stub_apps()
    try:
        mod = _load_agent("decide_refund")
        mod._REQUEST.clear()
        mod._REQUEST.update({"ticket": {"ticket_id": "FROM-REQUEST",
                                        "product_id": "P-1"}})
        picked = mod._ticket_arg({"ticket_id": "FROM-MODEL", "product_id": "P-2"})
        check(picked["ticket_id"] == "FROM-MODEL",
              "a usable model argument is used as given")
        check(mod._ticket_arg(None)["ticket_id"] == "FROM-REQUEST",
              "and None falls back to the request")
        check(mod._ticket_arg({"transcript": "no product_id"})["ticket_id"] == "FROM-REQUEST",
              "as does a ticket with no product_id, which no app path can use")
        check(mod._product_arg("P-9") == "P-9", "a given product id is used")
        check(mod._product_arg("") == "P-1",
              "and an empty one falls back to the request's ticket")
    finally:
        _restore_apps(saved)


def test_every_tool_call_is_recorded_not_just_the_last() -> None:
    """A two-tool run must be visible, not reported as a one-tool run.

    _record cleared its slot on each call, so a supervisor that called two tools reported
    only the second: the artifact would have said route=refund while the catalog app had
    also run, billed a model call, and possibly disagreed. The prompt asks for exactly one
    tool and every live run has made exactly one, but "the model was told to" is not
    evidence, and a slide claiming one app answered has to be able to show that.
    """
    saved, calls = _stub_apps()
    try:
        _stub_sdks("decide_refund")
        import types as _t
        strands = sys.modules["strands"]

        class _TwoToolAgent:
            def __init__(self, **kw):
                self.tools = {t.__name__: t for t in kw.get("tools", [])}

            def __call__(self, prompt):
                self.tools["catalog_lookup"](product_id="P-10000", question="returnable?")
                self.tools["decide_refund"]()
                return _t.SimpleNamespace(message={"content": [{"text": "two tools"}]})

        strands.Agent = _TwoToolAgent
        stage = pathlib.Path(tempfile.mkdtemp(prefix="agent-two-", dir=_TMP))
        shutil.copy2("reinvent_demo/orchestrator_runtime/agent.py", stage / "agent.py")
        caps, _ = _caps()
        caps.chat_status = apps.BackendStatus(name="chat", available=True,
                                              handle={"knowledge_base_id": "KB1"})
        caps.triage_status = apps.BackendStatus(name="triage", available=True,
                                                handle={"endpoint_name": "ep-1"})
        (stage / orchestrator._CONTEXT_FILE).write_text(
            orchestrator._runtime_context_blob(caps))
        sys.path.insert(0, str(stage))
        sys.modules.pop("agent", None)
        try:
            import importlib
            mod = importlib.import_module("agent")
        finally:
            sys.path.remove(str(stage))
            sys.modules.pop("agent", None)

        ticket = {"ticket_id": "T-5", "product_id": "P-10000", "transcript": "refund"}
        out = mod.route_request({"prompt": "refund please", "ticket": ticket})
    finally:
        _restore_apps(saved)

    check(out["tool_calls"] == ["catalog_lookup", "decide_refund"],
          f"both calls are recorded, in order ({out['tool_calls']})")
    check(out["route"] == "refund", "the answer is the LAST tool's, which the agent returned")
    check("called 2 tools" in out["reason"],
          f"and the reason says exactly one was expected ({out['reason'][:62]!r})")
    check(calls == ["chat_answer_kb", "refund_decide_tooluse"],
          f"both app functions really ran ({calls})")


def test_single_tool_run_records_one_call() -> None:
    out, _ = _call_agent("decide_refund", "refund for T-1")
    check(out["tool_calls"] == ["decide_refund"], f"one call recorded ({out['tool_calls']})")
    check("reason" not in out or not out["reason"],
          "and no reason, because exactly one tool is the expected case")


def test_multi_tool_reason_reaches_the_route_result() -> None:
    """The notebook and the slide-18 artifact must see it, not just the envelope."""
    caps, products = _caps()

    def fake_invoke(handle, request):
        return ({"route": "refund", "tool_name": "decide_refund",
                 "tool_result": {"refund_approved": False},
                 "tool_calls": ["catalog_lookup", "decide_refund"],
                 "reason": "the supervisor called 2 tools (catalog_lookup, decide_refund); "
                           "the answer is the last one's. Exactly one was expected"},
                demo_capture.TraceRef(mode="aws", synthetic=False), "")

    def fake_deploy(*, caps):
        return True, orchestrator.RuntimeHandle(agent_runtime_id="rt", agent_runtime_arn="arn"), ""

    real_d, real_i = orchestrator.deploy_orchestrator, orchestrator.invoke_orchestrator
    flag = config.AWS.deploy_orchestrator
    orchestrator.deploy_orchestrator = fake_deploy
    orchestrator.invoke_orchestrator = fake_invoke
    config.AWS.deploy_orchestrator = True
    try:
        res = orchestrator.route(_request(products), caps)
    finally:
        orchestrator.deploy_orchestrator = real_d
        orchestrator.invoke_orchestrator = real_i
        config.AWS.deploy_orchestrator = flag

    check("called 2 tools" in res.reason,
          f"the multi-tool reason survives into the RouteResult ({res.reason[:60]!r})")
    check(res.route == "refund", "while the route is still the answering tool's")


def test_no_tool_called_is_an_outcome_not_an_error() -> None:
    out, _ = _call_agent(None, "what is the weather")
    check(out["route"] == "cannot_route", "no tool call reads as cannot_route")
    check(out["reason"] == "the supervisor called no tool", "with the reason as data")
    check(out["agent_text"] == "I cannot help with that.",
          "and the model's own words are returned so the notebook can show them")
    check(out["tool_result"] == {}, "with no invented tool result")


def test_context_failure_uses_the_same_envelope() -> None:
    out, _ = _call_agent("decide_refund", "refund for T-1", context=False)
    check(out["route"] == "cannot_route", "a missing context reads as cannot_route")
    check("runtime context unavailable" in out["reason"], "with the cause named")
    check(set(("route", "tool_name", "tool_result")) <= set(out),
          "and the same keys, so the reader needs no special case")


def test_hosted_and_local_results_have_the_same_shape() -> None:
    """The slide-18 artifact must not depend on which path answered."""
    caps, products = _caps()
    req = _request(products)
    local = orchestrator.LocalSupervisor().run(req, caps, "req-local")

    saved, _ = _stub_apps()
    try:
        mod = _load_agent("decide_refund")
        envelope = mod.route_request(req)
    finally:
        _restore_apps(saved)

    def fake_invoke(handle, request):
        return envelope, demo_capture.TraceRef(mode="aws", synthetic=False,
                                                runtime_session_id="sess"), ""

    def fake_deploy(*, caps):
        return True, orchestrator.RuntimeHandle(
            agent_runtime_id="rt-1", agent_runtime_arn="arn:x"), ""

    real_d, real_i = orchestrator.deploy_orchestrator, orchestrator.invoke_orchestrator
    flag = config.AWS.deploy_orchestrator
    orchestrator.deploy_orchestrator = fake_deploy
    orchestrator.invoke_orchestrator = fake_invoke
    config.AWS.deploy_orchestrator = True
    try:
        hosted = orchestrator.route(req, caps)
    finally:
        orchestrator.deploy_orchestrator = real_d
        orchestrator.invoke_orchestrator = real_i
        config.AWS.deploy_orchestrator = flag

    check(hosted.route == local.route == "refund",
          f"both paths route to refund (hosted={hosted.route}, local={local.route})")
    check(hosted.tool_name == local.tool_name == "decide_refund", "with the same tool name")
    check(set(hosted.tool_result) == set(local.tool_result),
          f"and the SAME tool_result keys\n        hosted={sorted(hosted.tool_result)}"
          f"\n        local ={sorted(local.tool_result)}")
    check("route" not in hosted.tool_result and "agent_text" not in hosted.tool_result,
          "the envelope's own keys are unwrapped, not left inside tool_result")


def test_non_conforming_body_still_works() -> None:
    """A response without the nested key falls back to the whole dict."""
    caps, products = _caps()
    req = _request(products)

    def fake_invoke(handle, request):
        return ({"route": "refund", "tool_name": "decide_refund", "refund_approved": False},
                demo_capture.TraceRef(mode="aws", synthetic=False), "")

    def fake_deploy(*, caps):
        return True, orchestrator.RuntimeHandle(agent_runtime_id="rt", agent_runtime_arn="arn"), ""

    real_d, real_i = orchestrator.deploy_orchestrator, orchestrator.invoke_orchestrator
    flag = config.AWS.deploy_orchestrator
    orchestrator.deploy_orchestrator = fake_deploy
    orchestrator.invoke_orchestrator = fake_invoke
    config.AWS.deploy_orchestrator = True
    try:
        res = orchestrator.route(req, caps)
    finally:
        orchestrator.deploy_orchestrator = real_d
        orchestrator.invoke_orchestrator = real_i
        config.AWS.deploy_orchestrator = flag

    check(res.route == "refund", "a flat body is still routed")
    check(res.tool_result.get("refund_approved") is False,
          "and its payload is used as the tool result")


def test_agent_reported_reason_is_not_dropped() -> None:
    """A reason the AGENT gives is as much data as one the transport gives."""
    caps, products = _caps()

    def fake_invoke(handle, request):
        return ({"route": "cannot_route", "tool_name": "", "tool_result": {},
                 "reason": "the supervisor called no tool"},
                demo_capture.TraceRef(mode="aws", synthetic=False), "")

    def fake_deploy(*, caps):
        return True, orchestrator.RuntimeHandle(agent_runtime_id="rt", agent_runtime_arn="arn"), ""

    real_d, real_i = orchestrator.deploy_orchestrator, orchestrator.invoke_orchestrator
    flag = config.AWS.deploy_orchestrator
    orchestrator.deploy_orchestrator = fake_deploy
    orchestrator.invoke_orchestrator = fake_invoke
    config.AWS.deploy_orchestrator = True
    try:
        res = orchestrator.route(_request(products), caps)
    finally:
        orchestrator.deploy_orchestrator = real_d
        orchestrator.invoke_orchestrator = real_i
        config.AWS.deploy_orchestrator = flag

    check("called no tool" in res.reason,
          f"the agent's reason reaches the RouteResult ({res.reason!r})")


def main() -> int:
    print("test_hosted_route_envelope: both paths, one shape")
    try:
        test_entrypoint_returns_a_dict_not_a_json_string()
        test_envelope_carries_the_contract_keys()
        test_route_comes_from_the_tool_not_the_prose()
        test_the_prompt_carries_the_request_data()
        test_a_tool_called_with_no_arguments_still_routes()
        test_model_supplied_argument_wins_over_the_request()
        test_every_tool_call_is_recorded_not_just_the_last()
        test_single_tool_run_records_one_call()
        test_multi_tool_reason_reaches_the_route_result()
        test_no_tool_called_is_an_outcome_not_an_error()
        test_context_failure_uses_the_same_envelope()
        test_hosted_and_local_results_have_the_same_shape()
        test_non_conforming_body_still_works()
        test_agent_reported_reason_is_not_dropped()
    finally:
        shutil.rmtree(_TMP, ignore_errors=True)
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all hosted-envelope checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
