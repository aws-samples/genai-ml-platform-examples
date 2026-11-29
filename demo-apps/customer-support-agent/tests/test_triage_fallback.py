#!/usr/bin/env python3
"""Smoke test: an unavailable triage endpoint falls back and still classifies.

Credential-free and dependency-free, matching local_checks.py / test_chat_fallback.py.
Run with:

    ./.venv/bin/python -m tests.test_triage_fallback

Property 7: Unavailable backend falls back and still answers.

Fallback boundary (design "Error handling and fallbacks"): the fallback WIRING lives in the
caller (`aws_run.run_pass`, task 8), not inside the app functions -- the same boundary
decision the refund (4.4) and chat (5.4) paths made. So for this task the contract is:

  * setup_triage_endpoint surfaces an unavailable backend as BackendStatus(available=False)
    with a printable reason line (not an exception) -- here, the guard is on but the
    SageMaker execution role is missing; and
  * bedrock.triage_classify (the fallback target the caller uses when the endpoint is
    unavailable) yields a parseable triage classification, so the sample still gets routed.

Bonus (optional): triage_classify_qwen invokes the endpoint with the OpenAI chat payload
(a `messages` list plus a `response_format` json_schema for constrained decoding) and
normalizes the chat content into the triage contract; the prompt still ends with
`/no_think`.

These are smoke / example cases (1-3), not input-varying properties. The SageMaker and
Converse seams are faked so no boto3/sagemaker/credentials are used.

Validates: Requirements 2.5
"""

from __future__ import annotations

import io
import os
import sys

os.environ.setdefault("DEMO_MODE", "local")

from reinvent_demo import apps, bedrock, config, consumers  # noqa: E402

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


TICKET = {
    "ticket_id": "T-100001",
    "product_id": "P-10001",
    "customer_tier": "gold",
    "repeat_contact_count": 1,
    "weeks_since_order": 2,
    "transcript": "i want to return the Trail Runner 1000, order #A-12345",
}
INDEXED_PRODUCT = {"product_id": "P-10001", "return_class": "standard_30d",
                   "description": "Trail Runner 1000, returns accepted within 30 days"}
POLICY_INDEX = "RP-2026-01#1.0 returns; SP-2026-04#2.1 shipping"


def test_guard_on_missing_role_is_a_status_not_an_exception() -> None:
    """Guard on but no execution role: available=False with a printable reason naming the
    missing role, so the caller can print it and fall back (rather than a crash)."""
    saved_guard = config.AWS.deploy_triage
    saved_name = config.AWS.qwen_endpoint_name
    saved_role = config.AWS.sm_execution_role_arn
    saved_resolve = config.resolve_execution_role
    config.AWS.deploy_triage = True       # force the guard-on branch
    config.AWS.qwen_endpoint_name = ""    # not the reuse path
    config.AWS.sm_execution_role_arn = ""  # missing role
    # No role resolves (no env override, no SMUS session, no STS). Stub resolve to "" so the
    # test is hermetic regardless of any ambient AWS creds on the machine running it.
    config.resolve_execution_role = lambda refresh=False: ""  # type: ignore[assignment]
    try:
        status = apps.setup_triage_endpoint()
    finally:
        config.AWS.deploy_triage = saved_guard
        config.AWS.qwen_endpoint_name = saved_name
        config.AWS.sm_execution_role_arn = saved_role
        config.resolve_execution_role = saved_resolve  # type: ignore[assignment]

    check(status.available is False,
          "guard-on with no execution role surfaces available=False (not an exception)")
    check("DEMO_SM_EXEC_ROLE" in status.reason,
          "the status reason names the missing execution role (for the caller to print)")
    check(status.handle == {}, "a role-blocked setup created nothing (empty handle)")


def test_converse_fallback_produces_a_parseable_classification() -> None:
    """bedrock.triage_classify (the caller's fallback target) yields a parseable triage
    classification, so the sample still gets routed when the endpoint is unavailable."""
    original = bedrock.converse

    def fake_converse(system_text, user_text, *, model_id=None, cache_system=False,
                      max_tokens=256, temperature=0.0):
        # A clean triage JSON object the strict parser can read.
        return bedrock.ConverseResult(
            text='{"queue":"returns_specialist","priority":"P2",'
                 '"policy_citation":"RP-2026-01#1.0"}',
            input_tokens=90, output_tokens=20)

    bedrock.converse = fake_converse  # type: ignore[assignment]
    try:
        text, usage = bedrock.triage_classify(TICKET, INDEXED_PRODUCT, POLICY_INDEX)
    finally:
        bedrock.converse = original  # type: ignore[assignment]

    ok, obj, why = consumers.parse_strict(text)
    check(ok, f"fallback triage output parses under the strict contract ({why})")
    check(obj is not None and obj.get("queue") == "returns_specialist",
          "fallback classification carries the routed queue")
    check(isinstance(usage, consumers.Usage), "fallback returns a Usage for the cost model")


# --- Bonus: the create-path invoke sends the chat payload + response_format -------------


class _FakePredictor:
    """A stand-in for the JumpStartModel deploy handle (v2 SDK). Records the payload it was
    invoked with and returns a canned OpenAI chat-completion response shape
    ({"choices": [{"message": {"content": ...}}]}), which is the contract the JumpStart
    vLLM container serves for this model and the shape apps._extract_answer_text reads."""

    def __init__(self, content: str):
        self._content = content
        self.last_payload = None
        self.endpoint_name = "qwen3-triage-fake"

    def predict(self, payload):
        self.last_payload = payload
        return {"choices": [{"message": {"content": self._content}}]}


def test_qwen_invoke_sends_chat_payload_with_response_format() -> None:
    """triage_classify_qwen invokes the fake predictor with the OpenAI CHAT payload (a
    `messages` list plus a `response_format` json_schema for constrained decoding), and
    normalizes the chat content into the triage JSON contract."""
    content = ('{"queue":"returns_specialist","priority":"P2",'
               '"policy_citation":"RP-2026-01#1.0"}')
    fake = _FakePredictor(content)
    status = apps.BackendStatus(name="triage", available=True,
                                handle={"predictor": fake,
                                        "endpoint_name": fake.endpoint_name,
                                        "reused": False})

    text, usage = apps.triage_classify_qwen(TICKET, INDEXED_PRODUCT, POLICY_INDEX, status)

    check(fake.last_payload is not None, "the create path invoked predictor.predict")
    sent = fake.last_payload or {}
    # Chat contract: a messages list carrying the prompt (which still ends with /no_think).
    msgs = sent.get("messages")
    check(isinstance(msgs, list) and bool(msgs), "the payload uses the chat `messages` list")
    prompt_sent = (msgs[0].get("content") if msgs else "") or ""
    check(prompt_sent.rstrip().endswith(apps._NO_THINK),
          "the prompt sent to the endpoint ends with the /no_think command")
    # Constrained decoding: a json_schema response_format pinned to the triage contract.
    rf = sent.get("response_format") or {}
    check(rf.get("type") == "json_schema", "the payload requests a json_schema response_format")
    schema = ((rf.get("json_schema") or {}).get("schema") or {})
    props = schema.get("properties") or {}
    check(set(schema.get("required") or []) == {"queue", "priority", "policy_citation"},
          "the response_format schema requires the three triage keys")
    check((props.get("queue") or {}).get("enum") == list(config.QUEUES),
          "the response_format constrains queue to the QUEUES vocabulary")

    ok, obj, why = consumers.parse_strict(text)
    check(ok, f"chat content normalizes into the strict triage contract ({why})")
    check(obj is not None and obj.get("queue") == "returns_specialist",
          "normalized triage output carries the queue for grading")
    check(isinstance(usage, consumers.Usage), "invoke returns a Usage for the cost model")


def test_qwen_invoke_unparseable_content_stays_a_miss() -> None:
    """Residual reasoning / non-JSON chat content stays unparseable -> graded a miss,
    never gold-derived. (Constrained decoding makes this rare in practice, but the parser
    must still refuse an unreadable answer rather than fabricate one.)"""
    fake = _FakePredictor("<think>the customer wants a refund</think> sure thing!")
    status = apps.BackendStatus(name="triage", available=True,
                                handle={"predictor": fake,
                                        "endpoint_name": fake.endpoint_name,
                                        "reused": False})
    text, _ = apps.triage_classify_qwen(TICKET, INDEXED_PRODUCT, POLICY_INDEX, status)
    ok, _obj, _why = consumers.parse_strict(text)
    check(not ok, "unparseable chat content does not pass the strict triage contract (a miss)")


def main() -> int:
    print("test_triage_fallback: unavailable triage endpoint falls back and still classifies")
    test_guard_on_missing_role_is_a_status_not_an_exception()
    test_converse_fallback_produces_a_parseable_classification()
    test_qwen_invoke_sends_chat_payload_with_response_format()
    test_qwen_invoke_unparseable_content_stays_a_miss()
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all triage fallback checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
