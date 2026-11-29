#!/usr/bin/env python3
"""Property test: the refund product-lookup tool returns the v2 governed return class.

Credential-free and dependency-free, matching local_checks.py / test_converse_tool.py.
Run with:

    ./.venv/bin/python -m tests.test_refund_tool_lookup

Property 6: The refund tool returns the v2 governed return class.
Over generated v2 product dicts, asserts:
  * for a product id PRESENT in the v2 dict, the tool returns exactly that product's v2
    return_class (and echoes the product_id), never a different or fabricated class;
  * for an ABSENT id, the tool returns {"error": "unknown product"} and never invents a
    class -- which drives a Miss upstream rather than a guessed refund.

No boto3 and no credentials: make_product_lookup is a pure closure over the dict.

Validates: Requirements 3.2, 3.3, 3.5
"""

from __future__ import annotations

import os
import random
import sys

os.environ.setdefault("DEMO_MODE", "local")

from reinvent_demo import apps, config  # noqa: E402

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


def _gen_products_v2(rng: random.Random) -> dict[str, dict]:
    """A small v2 governed dict keyed by product_id, classes drawn from RETURN_CLASSES."""
    n = rng.randint(1, 8)
    out: dict[str, dict] = {}
    for _ in range(n):
        pid = f"P-{rng.randint(10000, 99999)}"
        out[pid] = {
            "product_id": pid,
            "name": f"item {pid}",
            "return_class": rng.choice(config.RETURN_CLASSES),
            "description": "desc",
        }
    return out


def test_present_ids_return_exact_v2_class() -> None:
    """For every present id, the tool returns that product's exact v2 return_class."""
    rng = random.Random(20261203)
    all_ok = True
    for _ in range(200):
        products_v2 = _gen_products_v2(rng)
        tool = apps.make_product_lookup(products_v2)
        for pid, product in products_v2.items():
            obs = tool("product_lookup", {"product_id": pid})
            if obs != {"product_id": pid, "return_class": product["return_class"]}:
                all_ok = False
    check(all_ok, "present id returns exactly {product_id, v2 return_class}")


def test_absent_ids_return_error_not_a_class() -> None:
    """For an absent id, the tool returns an error and never a fabricated class."""
    rng = random.Random(7)
    all_error = True
    never_class = True
    for _ in range(200):
        products_v2 = _gen_products_v2(rng)
        tool = apps.make_product_lookup(products_v2)
        # An id guaranteed absent from the generated dict.
        absent = "Z-00000"
        while absent in products_v2:
            absent += "0"
        obs = tool("product_lookup", {"product_id": absent})
        if obs != {"error": "unknown product"}:
            all_error = False
        if "return_class" in obs:
            never_class = False
    check(all_error, "absent id returns {'error': 'unknown product'}")
    check(never_class, "absent id never carries a return_class (no fabrication)")


def test_missing_or_empty_input_is_treated_as_unknown() -> None:
    """A tool call with no product_id (or None input) is an unknown product, not a crash."""
    products_v2 = {"P-10001": {"product_id": "P-10001", "return_class": "final_sale"}}
    tool = apps.make_product_lookup(products_v2)
    ok = (tool("product_lookup", {}) == {"error": "unknown product"}
          and tool("product_lookup", None) == {"error": "unknown product"})
    check(ok, "empty/None tool input resolves to unknown product, no exception")


def main() -> int:
    print("test_refund_tool_lookup: make_product_lookup returns the v2 governed class")
    test_present_ids_return_exact_v2_class()
    test_absent_ids_return_error_not_a_class()
    test_missing_or_empty_input_is_treated_as_unknown()
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all refund tool lookup checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
