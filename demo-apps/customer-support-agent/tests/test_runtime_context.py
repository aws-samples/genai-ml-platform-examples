"""Test: the hosted agent gets the capability inputs its tools read.

Credential-free and dependency-free. Run with:

    ./.venv/bin/python -m tests.test_runtime_context

`agent.py` held

    _RUNTIME_CONTEXT: dict = {}

with a comment saying the deploy path would populate it. Nothing did. So the supervisor
would route a request correctly and then every tool it routed to raised KeyError on its
first `_ctx(...)` read. The agent could not have answered anything.

The deploy now writes `runtime_context.json` into the archive and the agent loads it. This
module imports the REAL agent.py with only the two AgentCore/Strands SDKs stubbed, so the
loader under test is the one that ships.

Two decisions worth pinning:

  * The data is SHIPPED, not regenerated. `source.generate()` is deterministic and takes
    0.05s, so regenerating inside the runtime was tempting, but it couples the hosted
    agent's products to the runtime env matching the notebook's seed and sizing. A product
    set differing by one rewritten description gives a confidently wrong refund answer with
    nothing to show it. 0.39 MB in a 51 MB archive buys that risk away.

  * The runtime reconstructs BackendStatus from ids and never calls setup_chat_kb or
    setup_triage_endpoint. Those CREATE resources: a hosted agent that provisions a
    knowledge base on startup bills on startup.
"""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import sys
import tempfile
import types

os.environ.setdefault("DEMO_MODE", "local")
_TMP = pathlib.Path(tempfile.mkdtemp(prefix="aim363-ctx-test-"))
os.environ["DEMO_STATE_DIR"] = str(_TMP)

from reinvent_demo import apps, config, orchestrator, source  # noqa: E402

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


def _stub_sdks() -> None:
    """Stand in for bedrock_agentcore and strands, which exist only in the arm64 zip."""
    if "bedrock_agentcore" in sys.modules:
        return

    bac = types.ModuleType("bedrock_agentcore")
    bac_rt = types.ModuleType("bedrock_agentcore.runtime")

    class _App:
        def entrypoint(self, fn):
            return fn

        def run(self):
            raise AssertionError("app.run() must not be called at import")

    bac_rt.BedrockAgentCoreApp = _App
    bac.runtime = bac_rt
    sys.modules["bedrock_agentcore"] = bac
    sys.modules["bedrock_agentcore.runtime"] = bac_rt

    strands = types.ModuleType("strands")
    strands_models = types.ModuleType("strands.models")

    class _Agent:
        def __init__(self, **kw):
            self.kw = kw

        def __call__(self, prompt):
            raise AssertionError("the model must not be called in this test")

    strands.Agent = _Agent
    strands.tool = lambda fn: fn
    strands_models.BedrockModel = lambda **kw: kw
    strands.models = strands_models
    sys.modules["strands"] = strands
    sys.modules["strands.models"] = strands_models


def _caps(kb: str = "EBPIDTETTH", endpoint: str = "hf-qwen-923"):
    v2 = source.generate(config.DATA_VERSION_AFTER)
    products = {p["product_id"]: p for p in v2.products}
    return orchestrator.Capabilities(
        chat_status=apps.BackendStatus(name="chat", available=True,
                                       handle={"knowledge_base_id": kb} if kb else {}),
        triage_status=apps.BackendStatus(name="triage", available=True,
                                         handle={"endpoint_name": endpoint} if endpoint else {}),
        products_v2=products,
        policy_text=source._policy_text(v2.policies[0]),
        policy_index=source.policy_index(v2),
        indexed_products=products)


def _load_agent(context_blob: str | None):
    """Import the real agent.py from a staging dir, with the given context file."""
    _stub_sdks()
    stage = pathlib.Path(tempfile.mkdtemp(prefix="agent-stage-", dir=_TMP))
    shutil.copy2("reinvent_demo/orchestrator_runtime/agent.py", stage / "agent.py")
    if context_blob is not None:
        (stage / orchestrator._CONTEXT_FILE).write_text(context_blob)

    sys.path.insert(0, str(stage))
    for mod in [m for m in sys.modules if m == "agent"]:
        del sys.modules[mod]
    try:
        import importlib
        return importlib.import_module("agent")
    finally:
        sys.path.remove(str(stage))
        sys.modules.pop("agent", None)


# --------------------------------------------------------------------------


def test_context_populates_every_key_the_tools_read() -> None:
    caps = _caps()
    mod = _load_agent(orchestrator._runtime_context_blob(caps))
    check(mod._CONTEXT_ERROR == "", f"the context loaded cleanly ({mod._CONTEXT_ERROR!r})")
    for key in ("chat_status", "triage_status", "products_v2", "indexed_products",
                "policy_text", "policy_index"):
        try:
            mod._ctx(key)
            ok = True
        except KeyError:
            ok = False
        check(ok, f"_ctx({key!r}) resolves instead of raising KeyError")


def test_backend_handles_carry_exactly_what_the_apps_read() -> None:
    caps = _caps()
    mod = _load_agent(orchestrator._runtime_context_blob(caps))
    chat = mod._ctx("chat_status")
    triage = mod._ctx("triage_status")
    check(chat.handle["knowledge_base_id"] == "EBPIDTETTH",
          "chat_answer_kb's only handle read is present")
    check(triage.handle["endpoint_name"] == "hf-qwen-923",
          "the triage reuse path's only handle read is present")
    check(triage.handle.get("reused") is True,
          "and the triage handle is marked reused, so nothing deploys from the runtime")
    check(chat.available and triage.available, "both backends report available")


def test_shipped_products_match_the_notebook_exactly() -> None:
    """Not regenerated: the same dict the notebook routed against."""
    caps = _caps()
    mod = _load_agent(orchestrator._runtime_context_blob(caps))
    products = mod._ctx("products_v2")
    check(len(products) == len(caps.products_v2),
          f"all {len(caps.products_v2)} products are carried ({len(products)})")
    pid = next(iter(caps.products_v2))
    check(products[pid]["return_class"] == caps.products_v2[pid]["return_class"],
          "a product's return class round-trips, which is what refund reads")
    check(mod._ctx("indexed_products") is products,
          "indexed_products is the same object, as the notebook passes it")


def test_missing_context_file_is_reported_not_crashed() -> None:
    """A missing file must not become 'initialization time exceeded'."""
    mod = _load_agent(None)
    check(mod._CONTEXT_ERROR != "", "the error is recorded as data")
    check("not in the deployment archive" in mod._CONTEXT_ERROR,
          f"and names the cause ({mod._CONTEXT_ERROR[:60]!r})")
    # The entrypoint returns a DICT, not a JSON string: AgentCore encodes the return
    # value, so returning a string produced JSON inside JSON and the invoke path wrapped
    # it under 'value'. See tests/test_hosted_route_envelope.py.
    envelope = mod.route_request({"prompt": "Can I get a refund?"})
    check(isinstance(envelope, dict), f"a dict is returned (got {type(envelope).__name__})")
    check(envelope["route"] == "cannot_route",
          "the entrypoint answers cannot_route instead of raising")
    check("runtime context unavailable" in envelope["reason"],
          "with the reason the notebook can print")


def test_malformed_context_is_reported() -> None:
    mod = _load_agent("{not json")
    check("could not be read" in mod._CONTEXT_ERROR,
          f"a malformed context names its decode error ({mod._CONTEXT_ERROR[:50]!r})")


def test_absent_ids_degrade_one_tool_rather_than_the_agent() -> None:
    """A missing id makes that backend unavailable, with the app's fallback applying."""
    mod = _load_agent(orchestrator._runtime_context_blob(_caps(kb="", endpoint="")))
    check(mod._CONTEXT_ERROR == "", "the context still loads")
    check(mod._ctx("chat_status").available is False, "chat reports unavailable")
    check("no knowledge_base_id" in mod._ctx("chat_status").reason,
          "with the reason as data")
    check(mod._ctx("triage_status").available is False, "triage reports unavailable")
    check(len(mod._ctx("products_v2")) > 0, "while the governed data is still present")


def test_the_runtime_never_provisions() -> None:
    """Static check: setup_* functions create billable resources."""
    src = pathlib.Path("reinvent_demo/orchestrator_runtime/agent.py").read_text()
    for fn in ("setup_chat_kb", "setup_triage_endpoint"):
        check(fn not in src, f"agent.py never calls apps.{fn}")


def test_deploy_sets_demo_mode_on_the_runtime() -> None:
    """config reads DEMO_MODE at import; unset means local mode inside AWS."""
    src = pathlib.Path("reinvent_demo/orchestrator.py").read_text()
    check('"DEMO_MODE": "aws"' in src, "the deploy stamps DEMO_MODE=aws on the runtime")
    check('"AWS_REGION": config.AWS.region' in src, "and the resolved region")
    check("DEMO_AWS_PROFILE" in src and "deliberately NOT passed" in src,
          "and documents why no profile is passed")


def test_deploy_points_the_state_dir_at_a_writable_path() -> None:
    """Importing config CREATES directories, and /var/task is read-only.

    The runtime unpacks the archive into /var/task, so the import died with

        PermissionError: [Errno 13] Permission denied: '/var/task/.demo_state'

    and AgentCore could only report "Runtime initialization time exceeded", which named
    the symptom and hid the cause. Found by reading the runtime's CloudWatch log after
    several deploy cycles spent guessing.
    """
    src = pathlib.Path("reinvent_demo/orchestrator.py").read_text()
    check('"DEMO_STATE_DIR": _RUNTIME_STATE_DIR' in src,
          "the deploy sets DEMO_STATE_DIR on the runtime")
    check(orchestrator._RUNTIME_STATE_DIR.startswith("/tmp/"),
          f"at a writable path ({orchestrator._RUNTIME_STATE_DIR})")


def test_unwritable_state_dir_names_the_remedy() -> None:
    """The bare PermissionError gave no hint; the message now carries the fix."""
    import subprocess

    ro = _TMP / "readonly"
    ro.mkdir(exist_ok=True)
    ro.chmod(0o555)
    try:
        env = dict(os.environ, DEMO_STATE_DIR=str(ro / ".demo_state"))
        proc = subprocess.run(
            [sys.executable, "-c", "import reinvent_demo.config"],
            capture_output=True, text=True, env=env, cwd=".")
    finally:
        ro.chmod(0o755)

    err = proc.stderr
    check(proc.returncode != 0, "importing config on a read-only path still fails loudly")
    check("DEMO_STATE_DIR" in err, "and the error names the variable that fixes it")
    check("read-only filesystem" in err, "says why it happened")
    check("AgentCore runtime" in err, "and names where this was actually hit")


def test_context_is_part_of_the_staleness_fingerprint() -> None:
    """Pointing at a new knowledge base must trigger an update, not silent reuse."""
    a = orchestrator._source_digest(_caps(kb="KB-AAA"))
    b = orchestrator._source_digest(_caps(kb="KB-BBB"))
    check(a != b, "a different knowledge base id changes the digest")
    check(orchestrator._source_digest(_caps(kb="KB-AAA")) == a, "and the digest is stable")


def main() -> int:
    print("test_runtime_context: the hosted agent's tools can actually read their inputs")
    try:
        test_context_populates_every_key_the_tools_read()
        test_backend_handles_carry_exactly_what_the_apps_read()
        test_shipped_products_match_the_notebook_exactly()
        test_missing_context_file_is_reported_not_crashed()
        test_malformed_context_is_reported()
        test_absent_ids_degrade_one_tool_rather_than_the_agent()
        test_the_runtime_never_provisions()
        test_deploy_sets_demo_mode_on_the_runtime()
        test_deploy_points_the_state_dir_at_a_writable_path()
        test_unwritable_state_dir_names_the_remedy()
        test_context_is_part_of_the_staleness_fingerprint()
    finally:
        shutil.rmtree(_TMP, ignore_errors=True)
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all runtime-context checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
