"""Test: the printed walkthrough leads with the decision, and never softens an unknown.

Credential-free and dependency-free. Run with:

    ./.venv/bin/python -m tests.test_describe_route

Step 11 printed arns, a session id and a reason, and on the hosted path never showed the
request or the answer at all. When the result block was added it was a flat key dump, so
the refund answer read as

    refund_approved       False

fourth among six keys. The decision is the point of the beat; a reader should not have to
translate a bare False or hunt for it.

The rule this module defends: UNDETERMINED is its own outcome, never folded into the
negative one. An answer that cannot be read is a miss, and showing it as a denial would
turn an unreadable response into a confident decision. `bedrock._extract_bool` has no
`default` parameter for the same reason.
"""

from __future__ import annotations

import os
import pathlib
import shutil
import sys
import tempfile

os.environ.setdefault("DEMO_MODE", "local")
_TMP = pathlib.Path(tempfile.mkdtemp(prefix="aim363-describe-test-"))
os.environ["DEMO_STATE_DIR"] = str(_TMP)

from reinvent_demo import config, demo_capture, orchestrator  # noqa: E402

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


ARN = ("arn:aws:bedrock-agentcore:us-west-2:123456789012:runtime/"
       "aim363_orchestrator-EXAMPLE123")
HOSTED = demo_capture.TraceRef(mode="aws", synthetic=False, agent_runtime_arn=ARN,
                               runtime_session_id="aim363-4e787115ce8142f8bc896e0e9")
LOCAL = demo_capture.TraceRef(mode="local", synthetic=True)
HANDLE = orchestrator.RuntimeHandle(agent_runtime_id="aim363_orchestrator-EXAMPLE123",
                                     agent_runtime_arn=ARN)
REQUEST = {"prompt": "Can I get a refund for ticket T-100001?",
           "ticket": {"ticket_id": "T-100001", "product_id": "P-10582",
                      "product_name": "Ember Pack 1582", "channel": "phone",
                      "intent": "return_intent", "customer_tier": "standard",
                      "repeat_contact_count": 2,
                      "transcript": "i want to send back the Ember Pack 1582."}}


def _render(route: str, tool: str, tool_result: dict, *, hosted: bool = True) -> str:
    res = orchestrator.RouteResult(
        request_id="r", request=REQUEST["prompt"], route=route, tool_name=tool,
        tool_result=tool_result, trace=HOSTED if hosted else LOCAL,
        runtime=HANDLE if hosted else None)
    return orchestrator.describe_route(res, REQUEST)


REFUND_DENIED = {"ticket_id": "T-100001", "product_id": "P-10582",
                 "refund_approved": False, "answer_how": "json",
                 "reason": "Refund denied: hazmat items cannot be shipped back.",
                 "return_class": "hazmat_no_ship", "tool_snapshot_version": "v2"}


def test_a_json_verdict_is_not_shown_as_a_reason() -> None:
    """The live run produced reason={"refund_approved": false}, which is circular.

    apps.refund_decide_tooluse now passes prefer_prose=True, so the field is empty when
    the model returned only JSON, and the printed line says so rather than restating the
    verdict as its own justification.
    """
    out = _render("refund", "decide_refund", {**REFUND_DENIED, "reason": ""})
    flat = " ".join(out.split())
    check("the JSON verdict alone is not one" in flat,
          "an absent reason is explained, not faked")
    check("policy approves only standard_30d" in flat,
          "and the governed rule still carries the justification")


# --------------------------------------------------------------------------


def test_the_decision_leads_with_its_reason() -> None:
    out = _render("refund", "decide_refund", REFUND_DENIED)
    lines = [line for line in out.splitlines() if line.strip()]
    result_at = next(i for i, line in enumerate(lines) if line == "RESULT")
    check(lines[result_at + 1].strip().startswith("DECISION"),
          "DECISION is the first line of the result block")
    check("REFUND DENIED" in lines[result_at + 1],
          f"stated in words, not as a bare False ({lines[result_at + 1].strip()!r})")
    flat = " ".join(out.split())
    check("policy approves only standard_30d, and the governed class is hazmat_no_ship"
          in flat,
          "the governed data line says what the class was AND what the rule makes of it")
    check("hazmat items cannot be shipped back" in flat,
          "the model's own words are shown separately from the rule")
    check("governed source v2" in flat,
          "and the source version the class was read from")


def test_approved_and_denied_are_both_stated() -> None:
    denied = _render("refund", "decide_refund", REFUND_DENIED)
    approved = _render("refund", "decide_refund",
                       {**REFUND_DENIED, "refund_approved": True,
                        "return_class": "standard_30d",
                        "reason": "Refund approved: 30-day window applies."})
    check("REFUND DENIED" in denied and "REFUND APPROVED" not in denied,
          "a denial says DENIED only")
    check("REFUND APPROVED" in approved and "REFUND DENIED" not in approved,
          "an approval says APPROVED only")
    check("30-day window applies" in " ".join(approved.split()), "with its own words")
    check("the governed class IS standard_30d" in " ".join(approved.split()),
          "and the rule confirms the class matched")


def test_unreadable_answer_is_not_a_denial() -> None:
    """The honesty rule: a miss is not a decision."""
    out = _render("refund", "decide_refund",
                  {"ticket_id": "T-3", "refund_approved": None,
                   "answer_how": "undetermined", "reason": "",
                   "tool_snapshot_version": "v2"})
    check("UNDETERMINED" in out, "None reads as UNDETERMINED")
    check("REFUND DENIED" not in out, "and NOT as a denial")
    # The explanation wraps across lines, so match on collapsed whitespace rather than
    # on the literal layout.
    flat = " ".join(out.split())
    check("counts as a miss rather than a denial" in flat,
          "the wording says so explicitly")
    check("(nothing readable)" in out,
          "and an absent model reason is shown as absent, not invented")


def test_catalog_decision() -> None:
    out = _render("catalog", "catalog_lookup",
                  {"product_id": "P-10582", "return_class": "hazmat_no_ship",
                   "refund_eligible": False, "answer_how": "json",
                   "source_version": "v2"})
    check("NOT RETURNABLE" in out, "a catalog verdict is stated in words")
    check("return class hazmat_no_ship" in " ".join(out.split()),
          "with the class it came from")
    undet = _render("catalog", "catalog_lookup",
                    {"product_id": "P-1", "refund_eligible": None, "answer_how": "undetermined"})
    check("UNDETERMINED" in undet and "NOT RETURNABLE" not in undet,
          "and an unread verdict is UNDETERMINED, not a negative")


def test_triage_decision_is_parsed_not_guessed() -> None:
    good = f'{{"queue": "{config.QUEUES[0]}", "priority": "P2", ' \
           f'"policy_citation": "RP-2026-01#1.1"}}'
    out = _render("triage", "triage_ticket", {"triage": good})
    check(f"ROUTED TO {config.QUEUES[0]}" in out, "a valid triage answer names its queue")
    check("priority P2, citing RP-2026-01#1.1" in out, "with priority and citation")

    bad = _render("triage", "triage_ticket", {"triage": '{"queue": "not_a_real_queue"}'})
    check("UNDETERMINED" in bad, "an out-of-vocabulary queue is UNDETERMINED")
    check("did not satisfy the contract" in bad, "and the reason says why")
    check("not_a_real_queue" not in bad.split("raw tool result")[0],
          "the invalid queue is not presented as a routing decision")


def test_the_path_is_shown_and_matches_route_path() -> None:
    out = _render("refund", "decide_refund", REFUND_DENIED)
    call, backend = orchestrator.ROUTE_PATH["refund"]
    check("PATH TAKEN" in out, "the path section is present")
    check(call in out, f"the call comes from ROUTE_PATH ({call})")
    check(backend in out, "as does the backend it reaches")
    check("hosted on AgentCore Runtime" in out, "and the hosted path is named")
    check("aim363_orchestrator-EXAMPLE123" in out, "with the runtime id")


def test_local_path_is_distinguished() -> None:
    out = _render("refund", "decide_refund", REFUND_DENIED, hosted=False)
    check("local supervisor" in out, "a synthetic trace renders as the local path")
    check("hosted on AgentCore Runtime" not in out, "and not as hosted")
    check("the local supervisor (synthetic trace)" in out,
          "the trace block says what produced it")


def test_request_is_shown() -> None:
    out = _render("refund", "decide_refund", REFUND_DENIED)
    for needle, what in (("Can I get a refund for ticket T-100001?", "the prompt"),
                         ("T-100001", "the ticket id"),
                         ("Ember Pack 1582", "the product name"),
                         ("phone / return_intent", "channel and intent"),
                         ("send back the Ember Pack", "the transcript")):
        check(needle in out, f"{what} is printed")


def test_raw_result_is_still_shown_and_aligned() -> None:
    """The headline is a summary; the record itself must remain visible."""
    out = _render("refund", "decide_refund", REFUND_DENIED)
    check("raw tool result" in out, "the raw fields are kept below the headline")
    line = next(line for line in out.splitlines() if "tool_snapshot_version" in line)
    check(line.strip() != "tool_snapshot_versionv2",
          f"the longest key does not collide with its value ({line.strip()!r})")
    check(" v2" in line, "there is a separator before the value")


def test_empty_result_says_nothing_ran() -> None:
    out = _render("cannot_route", "", {})
    check("no capability produced a result" in out, "an empty result is stated plainly")
    check("DECISION" not in out, "with no decision headline invented for it")
    check("no capability was called" in out, "and the path says nothing ran")


def main() -> int:
    print("test_describe_route: lead with the decision, never soften an unknown")
    try:
        test_the_decision_leads_with_its_reason()
        test_approved_and_denied_are_both_stated()
        test_unreadable_answer_is_not_a_denial()
        test_catalog_decision()
        test_triage_decision_is_parsed_not_guessed()
        test_the_path_is_shown_and_matches_route_path()
        test_local_path_is_distinguished()
        test_request_is_shown()
        test_raw_result_is_still_shown_and_aligned()
        test_empty_result_says_nothing_ran()
    finally:
        shutil.rmtree(_TMP, ignore_errors=True)
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all describe-route checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
