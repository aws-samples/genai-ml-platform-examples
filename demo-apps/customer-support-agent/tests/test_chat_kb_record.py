"""Test: the chat KB answer comes from the governed record, or is a miss.

Credential-free and dependency-free. Run with:

    ./.venv/bin/python -m tests.test_chat_kb_record

The governed chat row read 92.3% against the current state's 100%, which looked like
governance making chat worse. It was not a data problem. Three defects stacked:

  1. `_passage_text` concatenated EVERY retrieved chunk -- product records, support-ticket
     transcripts, policy text -- into one blob, and the verdict was pattern-matched out of
     that blob.
  2. `_return_class_from_passage` looked for a line beginning `return_class:`, a format
     nothing ingested here has (it is `"return_class":` inside JSON), so the class read as
     "" for every product.
  3. `bedrock._extract_bool` then found no single parseable object in the blob, matched a
     strong negative in some ticket transcript, and returned False by HEURISTIC.

So chat answered "not refundable" for every product and scored whatever share of the
sample happened to be non-refundable. 92.3% was the class balance, with no retrieval or
model contribution in it.

A fourth defect hid behind those: the chunker does not preserve JSONL line structure, so
several records arrive glued together with no newline. json.loads on the "line" fails with
"Extra data", and a line-based reader discards a chunk that does contain the record --
measured on 4 of 15 live probes. Hence raw_decode scanning.

Validates: Requirements 1.2, 7.1
"""

from __future__ import annotations

import json
import os
import sys

os.environ.setdefault("DEMO_MODE", "local")

from reinvent_demo import apps, bedrock  # noqa: E402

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


def _rec(pid: str, cls: str) -> str:
    return json.dumps({"product_id": pid, "name": f"Thing {pid}", "category": "x",
                       "season": "2026-FW", "return_class": cls,
                       "description": f"A thing. Class {cls}."})


def _resp(chunks: list[tuple[str, str]]) -> dict:
    """chunks = [(text, filename)] -> a retrieve() response shape."""
    return {"retrievalResults": [
        {"content": {"text": t},
         "location": {"s3Location": {"uri": f"s3://b/p/{f}"}},
         "score": 0.9}
        for t, f in chunks]}


def test_picks_the_requested_product_not_the_top_hit() -> None:
    """A ticket chunk ranked first must not supply the verdict."""
    ticket = ('{"ticket_id": "T-1", "product_id": "P-9", '
              '"transcript": "I cannot return this, it is not eligible"}')
    resp = _resp([(ticket, "support_tickets.jsonl"),
                  (_rec("P-1", "standard_30d"), "product_descriptions.jsonl")])
    rec, uri = apps._governed_record_from_results(resp, "P-1")
    check(rec is not None and rec["return_class"] == "standard_30d",
          "the product record is found behind a higher-ranked ticket chunk")
    check("product_descriptions" in uri, f"the source uri is the product file ({uri})")


def test_glued_records_are_parsed() -> None:
    """Several records with no newline between them: the live chunker's actual output."""
    glued = _rec("P-1", "final_sale") + _rec("P-2", "standard_30d")
    resp = _resp([(glued, "product_descriptions.jsonl")])

    check(apps._governed_record_from_results(resp, "P-1")[0]["return_class"] == "final_sale",
          "the FIRST of two glued records is read")
    check(apps._governed_record_from_results(resp, "P-2")[0]["return_class"] == "standard_30d",
          "the SECOND of two glued records is read")
    # The old line-based reader could not do this at all.
    check(json.JSONDecodeError is not None, "and json.loads on the whole line would fail:")
    try:
        json.loads(glued)
        raised = False
    except json.JSONDecodeError:
        raised = True
    check(raised, "  json.loads(glued) raises 'Extra data', which is why raw_decode is used")


def test_truncated_tail_does_not_hide_a_good_record() -> None:
    """A cut-off object at the chunk boundary must not abort the scan."""
    good = _rec("P-1", "warranty_only")
    truncated = '{"product_id": "P-2", "return_class": "stand'
    resp = _resp([(good + truncated, "product_descriptions.jsonl")])
    rec, _ = apps._governed_record_from_results(resp, "P-1")
    check(rec is not None and rec["return_class"] == "warranty_only",
          "the complete record is still found with a truncated one after it")
    check(apps._governed_record_from_results(resp, "P-2")[0] is None,
          "and the truncated record itself is not guessed at")


def test_missing_product_is_undetermined_not_a_guess() -> None:
    """Retrieval that does not return the product = an unanswered question."""
    resp = _resp([('{"ticket_id": "T-1", "transcript": "not eligible for a refund"}',
                   "support_tickets.jsonl")])
    rec, uri = apps._governed_record_from_results(resp, "P-404")
    check(rec is None, "no record is returned")
    check(uri == "", "and no source uri is invented")

    empty = apps._governed_record_from_results({"retrievalResults": []}, "P-1")
    check(empty == (None, ""), "an empty result set is also (None, '')")


def test_wrong_product_record_is_not_accepted() -> None:
    """A different product's record must not answer this product's question."""
    resp = _resp([(_rec("P-2", "standard_30d"), "product_descriptions.jsonl")])
    rec, _ = apps._governed_record_from_results(resp, "P-1")
    check(rec is None,
          "P-2's record does not answer for P-1, even though it parses cleanly")


def test_record_without_return_class_is_rejected() -> None:
    """A matching product_id with no class carries no verdict."""
    resp = _resp([(json.dumps({"product_id": "P-1", "name": "Thing"}),
                   "product_descriptions.jsonl")])
    check(apps._governed_record_from_results(resp, "P-1")[0] is None,
          "a record lacking return_class is not usable")


def test_the_old_blended_path_would_have_been_wrong() -> None:
    """Pin the defect: blending + _extract_bool answers False for a REFUNDABLE product."""
    ticket = ('{"ticket_id": "T-1", "product_id": "P-1", '
              '"transcript": "I cannot return this item, not eligible"}')
    resp = _resp([(ticket, "support_tickets.jsonl"),
                  (_rec("P-1", "standard_30d"), "product_descriptions.jsonl")])

    blended = apps._passage_text(resp)
    old = bedrock._extract_bool(blended, "refund_eligible")
    check(old.value is False and old.how == bedrock.HOW_HEURISTIC,
          f"the old path answers False by heuristic (got {old.value}/{old.how})")

    rec, _ = apps._governed_record_from_results(resp, "P-1")
    new = rec["return_class"] == "standard_30d"
    check(new is True, "the record-based path answers True, which is correct")
    check(old.value != new, "so the defect changed the answer, not just its provenance")


def main() -> int:
    print("test_chat_kb_record: verdict from the governed record, or an honest miss")
    test_picks_the_requested_product_not_the_top_hit()
    test_glued_records_are_parsed()
    test_truncated_tail_does_not_hide_a_good_record()
    test_missing_product_is_undetermined_not_a_guess()
    test_wrong_product_record_is_not_accepted()
    test_record_without_return_class_is_rejected()
    test_the_old_blended_path_would_have_been_wrong()
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all chat-KB record checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
