"""Test: the governed pass waits for an index that can answer, not one that says COMPLETE.

Credential-free and dependency-free. Run with:

    ./.venv/bin/python -m tests.test_kb_readiness

A Bedrock ingestion job reporting COMPLETE does not mean the vector index is queryable.
Measured on a first run in a fresh namespace: the job completed at 05:50:27, the governed
pass started at 05:52:00, and the first four retrievals came back with 0, 0, 4 and 3
passages, none containing the product asked about. Everything from 05:52:12 onward
returned 16 to 20 and parsed cleanly.

The scoreboard recorded chat accuracy on rewritten products as 96.2% current against
50.0% governed, with "regressed" beside it, in the one column this demo argues improves
things. Nothing on the board said the cause was a cold index. The provenance row was the
only hint: 85.9% of answers read from model output, chat 50%, which is what that row
exists for.

The existing knowledge base never showed this because it was ingested days earlier. A
fresh namespace is what every reader gets on their first run, so this was shipping.

Two properties carry the fix:

  1. Readiness is the thing the pass depends on. The probe runs the same `retrieve` the
     graded path runs and requires the same `_governed_record_from_results` to find the
     product. A probe that asked an easier question would pass while the pass still
     missed.

  2. A timeout reports and continues. The pass then records misses, which is the correct
     result for an index that cannot answer, and the reason says it was readiness rather
     than accuracy.
"""

from __future__ import annotations

import os
import pathlib
import sys
import tempfile

os.environ.setdefault("DEMO_MODE", "aws")
os.environ.setdefault("DEMO_STATE_DIR",
                      str(pathlib.Path(tempfile.gettempdir()) / f"aim363-kbready-{os.getpid()}"))

ROOT = pathlib.Path(__file__).resolve().parent.parent

from reinvent_demo import apps  # noqa: E402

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


PRODUCTS = {f"P-{i}": {"product_id": f"P-{i}", "return_class": "standard_30d"}
            for i in (10, 11, 12)}

READY = {"retrievalResults": [{
    "content": {"text": '{"product_id": "P-10", "return_class": "standard_30d"}'},
    "location": {"s3Location": {"uri": "s3://b/v2/product_descriptions.jsonl"}}}]}

# The two cold shapes actually observed: nothing at all, then policy chunks with the
# product record absent. Both must read as not-ready.
EMPTY = {"retrievalResults": []}
WRONG_CONTENT = {"retrievalResults": [{
    "content": {"text": '{"policy_id": "RP-2026-06", "title": "Returns & Refunds"}'},
    "location": {"s3Location": {"uri": "s3://b/v2/return_policies.jsonl"}}}]}


def _status(available: bool = True, kb: str = "KB1") -> apps.BackendStatus:
    return apps.BackendStatus(name="chat", available=available,
                              handle={"knowledge_base_id": kb} if kb else {})


def _patch(sequence):
    """Make `_retrieve` return each response in turn, repeating the last one."""
    calls = {"n": 0}
    original = apps._retrieve

    def fake(kb_id, query_text, *, n_results=20):
        calls["n"] += 1
        return sequence[min(calls["n"], len(sequence)) - 1]

    apps._retrieve = fake
    return original, calls


def test_a_warm_index_costs_one_probe() -> None:
    original, calls = _patch([READY])
    try:
        r = apps.wait_for_kb_ready(_status(), PRODUCTS, tries=5, delay=0)
    finally:
        apps._retrieve = original
    check(r["ready"], "a queryable index reports ready")
    check(calls["n"] == 1, f"after a single probe ({calls['n']})")
    check(r["waited_s"] == 0.0, "and the run that was already fine waits no time")


def test_a_cold_index_is_waited_for() -> None:
    """Both observed cold shapes, in the order they appeared."""
    original, calls = _patch([EMPTY, EMPTY, WRONG_CONTENT, READY])
    try:
        r = apps.wait_for_kb_ready(_status(), PRODUCTS, tries=8, delay=0)
    finally:
        apps._retrieve = original
    check(r["ready"], "it becomes ready once the record is retrievable")
    check(calls["n"] == 4, f"after probing through the cold responses ({calls['n']})")
    check(str(r["attempts"]) in r["reason"], "and the reason records which attempt won")


def test_passages_without_the_product_are_not_ready() -> None:
    """The four failures returned 0, 0, 4 and 3 passages. A count is not readiness.

    This is the check that matters: a probe asserting "some results came back" would have
    passed on the two that returned policy chunks, declared the index ready, and left the
    50% accuracy figure exactly where it was.
    """
    original, _ = _patch([WRONG_CONTENT])
    try:
        r = apps.wait_for_kb_ready(_status(), PRODUCTS, tries=2, delay=0)
    finally:
        apps._retrieve = original
    check(not r["ready"],
          "results that do not contain the probe product are not ready")
    check("never returned the governed record" in r["reason"],
          f"and the reason says what was missing ({r['reason'][:58]!r})")


def test_a_timeout_reports_and_does_not_raise() -> None:
    original, calls = _patch([EMPTY])
    try:
        r = apps.wait_for_kb_ready(_status(), PRODUCTS, tries=4, delay=0)
    finally:
        apps._retrieve = original
    check(r["ready"] is False, "a never-ready index returns ready=False")
    check(calls["n"] == 4, f"having used its attempts ({calls['n']})")
    check("readiness" in r["reason"] and "not an accuracy" in r["reason"],
          "and the reason distinguishes readiness from accuracy, which is the whole point")


def test_a_retrieve_error_is_recorded_not_raised() -> None:
    original = apps._retrieve

    def boom(kb_id, query_text, *, n_results=20):
        raise RuntimeError("ValidationException: knowledge base not ready")

    apps._retrieve = boom
    try:
        r = apps.wait_for_kb_ready(_status(), PRODUCTS, tries=2, delay=0)
    finally:
        apps._retrieve = original
    check(not r["ready"], "an erroring probe is not ready")
    check("ValidationException" in r["reason"],
          f"and the error is carried as data ({r['reason'][:50]!r})")


def test_no_backend_is_not_an_error() -> None:
    """Guard off, or an unavailable backend: nothing to probe, and that is fine."""
    r = apps.wait_for_kb_ready(_status(available=False), PRODUCTS, tries=3, delay=0)
    check(not r["ready"] and r["attempts"] == 0, "no probe is attempted")
    check("falls back to Converse" in r["reason"], "and the reason says what happens next")
    r = apps.wait_for_kb_ready(_status(), {}, tries=3, delay=0)
    check(not r["ready"] and "no products" in r["reason"],
          "and an empty product set says so rather than probing for nothing")


def test_the_probe_is_deterministic() -> None:
    """Two runs probe the same product, so a failure is reproducible."""
    original, _ = _patch([EMPTY])
    try:
        a = apps.wait_for_kb_ready(_status(), PRODUCTS, tries=1, delay=0)
        b = apps.wait_for_kb_ready(_status(), PRODUCTS, tries=1, delay=0)
    finally:
        apps._retrieve = original
    check(a["probe_product"] == b["probe_product"] == min(PRODUCTS),
          f"the same product is probed every time ({a['probe_product']})")


def test_the_probe_and_the_graded_path_share_one_retrieve() -> None:
    """A probe with its own retrieve call would drift from the path it is vouching for."""
    src = pathlib.Path(apps.__file__).read_text()
    # Counted from the syntax tree, not the text. `chat_answer_kb`'s docstring says
    # "Queries bedrock-agent-runtime.retrieve(...)", which a grep counts as a second call
    # site; this guard tripped on that prose before it ever saw real duplication.
    import ast
    calls = sum(
        1 for node in ast.walk(ast.parse(src))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        and node.func.attr == "retrieve"
    )
    check(calls == 1, f"exactly one .retrieve() call node in apps.py ({calls})")
    for fn in ("def chat_answer_kb(", "def wait_for_kb_ready("):
        body = src.split(fn, 1)[1].split("\ndef ", 1)[0]
        check("_retrieve(" in body, f"{fn.split('(')[0][4:]} goes through _retrieve")
    check("numberOfResults" in src.split("def _retrieve(", 1)[1].split("\ndef ", 1)[0],
          "and the result count lives in that one place")


def test_the_notebook_waits_before_the_governed_pass() -> None:
    nb = (ROOT / "nbsrc" / "05_aws_consumers_and_drift.py").read_text()
    wait_at = nb.find("apps.wait_for_kb_ready(")
    gov_at = nb.find("phase=evidence.GOVERNED")
    check(wait_at > 0, "notebook 05 waits for the index")
    check(wait_at < gov_at,
          f"before the governed pass runs (wait {wait_at}, pass {gov_at})")
    check("INDEX NOT READY" in nb,
          "and prints loudly when it gave up, so a 50% row is explainable")


def main() -> int:
    print("test_kb_readiness: wait for an index that answers, not one that says COMPLETE")
    test_a_warm_index_costs_one_probe()
    test_a_cold_index_is_waited_for()
    test_passages_without_the_product_are_not_ready()
    test_a_timeout_reports_and_does_not_raise()
    test_a_retrieve_error_is_recorded_not_raised()
    test_no_backend_is_not_an_error()
    test_the_probe_is_deterministic()
    test_the_probe_and_the_graded_path_share_one_retrieve()
    test_the_notebook_waits_before_the_governed_pass()
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all kb-readiness checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
