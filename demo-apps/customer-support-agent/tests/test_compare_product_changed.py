#!/usr/bin/env python3
"""Property test: the refund comparison selects a product that actually changed.

Credential-free and dependency-free, matching local_checks.py / test_refund_miss.py.
Run with:

    ./.venv/bin/python -m tests.test_compare_product_changed

Property 8: The comparison product actually changed between v1 and v2.
Over generated v2 sources (varying the seed so the rewrite plan differs), asserts
`aws_run.compare_refund_v1_v2`:
  * selects a product whose `return_class` differs between v1 and v2, drawn from
    `v2.rewritten_ids`,
  * makes that selection DETERMINISTICALLY for a fixed input (two calls on the same
    v1/v2 pick the same product),
  * returns the two verdicts, both `answer_how` values, and the gold answer.

Sources are regenerated for each seed by mutating `config.SIZING.seed` on the module-level
singleton (which `source.generate` reads live), restored afterwards, with the dataset sized
down for speed. The model calls are faked -- `apps.refund_decide_tooluse` and
`bedrock.refund_decide` are patched to read the return class straight off the product/tool
dict they are handed and return a clean decision -- so NO boto3/credentials are used, and
the fakes let the test confirm the v1 side reads the stale class and the v2 side the
governed class.

Validates: Requirements 5.1, 5.2
"""

from __future__ import annotations

import os
import sys

os.environ.setdefault("DEMO_MODE", "local")

from reinvent_demo import aws_run, bedrock, config, consumers, source  # noqa: E402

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


def _sources_for_seed(seed: int):
    """Build v1 and v2 Sources for a seed by mutating the SIZING singleton `generate` reads.

    Determinism note: `source.generate` reads `config.SIZING.seed` live, so setting it on
    the singleton is enough; no module reload is needed. The caller restores the seed.
    """
    config.SIZING.seed = seed
    v1 = source.generate(config.DATA_VERSION_BEFORE)
    v2 = source.generate(config.DATA_VERSION_AFTER)
    v1_products = {p["product_id"]: p for p in v1.products}
    v2_products = {p["product_id"]: p for p in v2.products}
    return v1_products, v2_products, v2


def _clean_decision_from_class(return_class: str) -> dict:
    """A clean refund decision derived from a return class (approved iff standard_30d).

    Stands in for the model reading the product, so the test can verify which class each
    side actually read without any live inference.
    """
    return {
        "refund_approved": return_class == "standard_30d",
        "answer_how": bedrock.HOW_JSON,
        "reason": f"class={return_class}",
    }


def fake_tooluse(ticket, products_v2, policy_text, *, model_id=None):
    """Fake v2 tool-use path: read the class off the supplied v2 tool dict."""
    prod = products_v2.get(ticket["product_id"], {})
    d = _clean_decision_from_class(prod.get("return_class", ""))
    d.update({"ticket_id": ticket["ticket_id"], "product_id": ticket["product_id"],
              "tool_snapshot_version": "v2"})
    return d, consumers.Usage()


def fake_refund(ticket, tool_product, policy_text, cache=True):
    """Fake Converse refund path: read the class off the product dict handed in."""
    d = _clean_decision_from_class(tool_product.get("return_class", ""))
    d.update({"ticket_id": ticket["ticket_id"], "product_id": ticket["product_id"],
              "tool_snapshot_version": tool_product.get("_version", "?")})
    return d, consumers.Usage()


def main() -> int:
    print("test_compare_product_changed: comparison selects a genuinely changed product")

    saved_tool = apps_refund = aws_run.apps.refund_decide_tooluse
    saved_refund = bedrock.refund_decide
    saved_seed = config.SIZING.seed
    saved_n_products = config.SIZING.n_products
    saved_n_tickets = config.SIZING.n_tickets

    # Size the dataset down so 24 seeds x 2 versions regenerate quickly, while keeping
    # enough products/tickets that a rewrite plan (and a return-intent ticket for it)
    # still lands.
    config.SIZING.n_products = 120
    config.SIZING.n_tickets = 800

    aws_run.apps.refund_decide_tooluse = fake_tooluse  # type: ignore[assignment]
    bedrock.refund_decide = fake_refund  # type: ignore[assignment]

    all_from_rewritten = True
    all_class_differs = True
    all_deterministic = True
    all_shape_ok = True
    all_sides_read_right = True
    seeds_with_a_pick = 0

    expected_keys = {"ticket_id", "product_id", "class_v1", "class_v2",
                     "refund_approved_v1", "refund_how_v1",
                     "refund_approved_v2", "refund_how_v2",
                     "gold_refund_eligible"}
    try:
        for seed in range(20261203, 20261203 + 24):
            v1_products, v2_products, v2 = _sources_for_seed(seed)
            # Only rewritten products with a return-intent ticket are comparable; a tiny
            # dataset may have a rewritten id with no return-intent ticket, so guard.
            comparable = any(
                x["intent"] == "return_intent" and x["product_id"] in set(v2.rewritten_ids)
                and v1_products[x["product_id"]]["return_class"]
                != v2_products[x["product_id"]]["return_class"]
                for x in v2.tickets)
            if not v2.rewritten_ids or not comparable:
                continue
            seeds_with_a_pick += 1

            r1 = aws_run.compare_refund_v1_v2(v1_products, v2_products, v2,
                                              products_v2_for_tool=v2_products)
            r2 = aws_run.compare_refund_v1_v2(v1_products, v2_products, v2,
                                              products_v2_for_tool=v2_products)

            pid = r1["product_id"]
            if pid not in set(v2.rewritten_ids):
                all_from_rewritten = False
            if v1_products[pid]["return_class"] == v2_products[pid]["return_class"]:
                all_class_differs = False
            if r1["class_v1"] == r1["class_v2"]:
                all_class_differs = False
            if r2["product_id"] != pid:
                all_deterministic = False
            if not expected_keys.issubset(set(r1)):
                all_shape_ok = False
            # v1 side must have read the stale class; v2 side the governed class.
            if r1["refund_approved_v1"] != (r1["class_v1"] == "standard_30d"):
                all_sides_read_right = False
            if r1["refund_approved_v2"] != (r1["class_v2"] == "standard_30d"):
                all_sides_read_right = False
    finally:
        aws_run.apps.refund_decide_tooluse = saved_tool  # type: ignore[assignment]
        bedrock.refund_decide = saved_refund  # type: ignore[assignment]
        config.SIZING.seed = saved_seed
        config.SIZING.n_products = saved_n_products
        config.SIZING.n_tickets = saved_n_tickets

    check(seeds_with_a_pick > 0, "at least one seed produced a comparable rewritten product")
    check(all_from_rewritten, "selected product is drawn from v2.rewritten_ids")
    check(all_class_differs, "selected product's return_class differs between v1 and v2")
    check(all_deterministic, "selection is deterministic for a fixed input (two calls agree)")
    check(all_shape_ok, "result carries both verdicts, both answer_how, and the gold answer")
    check(all_sides_read_right,
          "v1 side reads the stale class, v2 side reads the governed class")

    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all comparison-product checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
