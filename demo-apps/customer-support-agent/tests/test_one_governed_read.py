#!/usr/bin/env python3
"""Property test: the governed read is a single call that reports its source.

Credential-free and dependency-free, matching local_checks.py / test_refund_miss.py.
Run with:

    ./.venv/bin/python -m tests.test_one_governed_read

Property 5: All three apps read through the one governed read.
The three apps all consume the product dict returned by ONE
`aws_run.read_governed_product` call; the once-per-run wiring (call it once, hand the dict
to each app) lives in the notebook (task 10), so `run_pass` itself does NOT call
`read_governed_product`. This test therefore pins the contract the notebook wiring relies
on, over generated backends, with NO AWS:

  * `read_governed_product(gp)` performs exactly ONE governed read against the supplied
    `gp` (a single subscription resolve, or a single prefix download on fallback), never a
    per-app fan-out, and
  * the returned `source` is one of `subscription`, `catalog`, or `local`, exactly the
    three the notebook prints per app (Req 4.3).

Backed by a fake `GovernedProductAWS` that COUNTS its calls and can be steered down each of
the three source paths; over many generated products and each path, the source stays
in-vocabulary and the call count is exactly one. Also asserts `run_pass` never reaches
`read_governed_product`, so the single read cannot be duplicated inside the pass.

Validates: Requirements 4.1, 4.2, 4.3, 4.4
"""

from __future__ import annotations

import json
import os
import random
import sys

os.environ.setdefault("DEMO_MODE", "local")

from reinvent_demo import aws_run, config, consumers, source  # noqa: E402

FAILURES: list[str] = []
CHECKS = 0
VALID_SOURCES = {"subscription", "catalog", "local"}


def check(cond: bool, msg: str) -> None:
    global CHECKS
    CHECKS += 1
    if cond:
        print(f"  ok    {msg}")
    else:
        FAILURES.append(msg)
        print(f"  FAIL  {msg}")


def _gen_products(rng: random.Random) -> dict[str, dict]:
    n = rng.randint(1, 6)
    out: dict[str, dict] = {}
    for _ in range(n):
        pid = f"P-{rng.randint(10000, 99999)}"
        out[pid] = {"product_id": pid, "name": f"item {pid}",
                    "return_class": rng.choice(config.RETURN_CLASSES),
                    "description": f"desc for {pid}"}
    return out


def _jsonl(products: dict[str, dict]) -> bytes:
    return "\n".join(json.dumps(p) for p in products.values()).encode("utf-8")


class _FakeGP:
    """A GovernedProductAWS stand-in that counts reads and reports one of three paths.

    path='subscription' -> subscribed_collection_locations returns a product_descriptions
                           collection with an s3_uri, and read_subscribed_jsonl returns the
                           bytes (source='subscription').
    path='catalog'      -> subscription resolve returns no product_descriptions (reason),
                           and download_prefix yields a product_descriptions.jsonl on disk
                           (source='catalog').
    path='local'        -> subscription resolve fails and download_prefix yields nothing, so
                           read_governed_product regenerates locally (source='local').
    """

    def __init__(self, path: str, products: dict[str, dict]):
        self.path = path
        self.products = products
        self.subscription_calls = 0
        self.download_calls = 0

    def subscribed_collection_locations(self, product_name: str) -> dict:
        self.subscription_calls += 1
        if self.path == "subscription":
            return {"subscription_id": "sub-1",
                    "collections": {"product_descriptions": {
                        "name": "product_descriptions",
                        "s3_uri": "s3://bucket/governed/v2/product_descriptions.jsonl",
                        "asset_id": "a-1", "connection_id": "c-1"}}}
        if self.path == "catalog":
            return {"collections": {}, "reason": "product_descriptions not in subscription"}
        raise RuntimeError("subscription resolve failed (no project membership)")

    def read_subscribed_jsonl(self, s3_uri: str) -> bytes:
        return _jsonl(self.products)

    def download_prefix(self, root, dest) -> dict:
        self.download_calls += 1
        import pathlib
        dest = pathlib.Path(dest)
        dest.mkdir(parents=True, exist_ok=True)
        if self.path == "catalog":
            (dest / "product_descriptions.jsonl").write_bytes(_jsonl(self.products))
            return {"objects": len(self.products), "root": str(root)}
        # local path: no objects downloaded -> _load_products_from_s3 regenerates locally
        return {"objects": 0, "root": str(root)}

    @property
    def total_reads(self) -> int:
        return self.subscription_calls + self.download_calls


def test_source_reporting_contract() -> None:
    """Over generated products and each of the three paths, read_governed_product reports a
    source in {subscription, catalog, local} and performs exactly one governed read."""
    rng = random.Random(20261203)
    all_in_vocab = True
    all_single_read = True
    saw = set()
    for _ in range(120):
        products = _gen_products(rng)
        for path in ("subscription", "catalog", "local"):
            gp = _FakeGP(path, products)
            res = aws_run.read_governed_product(gp)
            saw.add(res.get("source"))
            if res.get("source") not in VALID_SOURCES:
                all_in_vocab = False
            # Exactly one governed read: subscription resolves once (and reads the object
            # via the same resolve), or falls back to a single prefix download. Never both
            # a successful subscription AND a download, and never a per-app fan-out.
            if path == "subscription":
                single = gp.subscription_calls == 1 and gp.download_calls == 0
            else:
                # fallback path: one subscription attempt, then exactly one download.
                single = gp.subscription_calls == 1 and gp.download_calls == 1
            if not single:
                all_single_read = False

    check(all_in_vocab, "read_governed_product source is always subscription|catalog|local")
    check(saw == VALID_SOURCES, "all three source paths are exercised and reported")
    check(all_single_read, "read_governed_product performs exactly one governed read")


def test_run_pass_does_not_read_governed_product() -> None:
    """run_pass must NOT call read_governed_product -- the single read is the notebook's
    job (task 10), so the pass cannot duplicate it. Poison the symbol and run a pass."""
    saved = aws_run.read_governed_product
    calls = {"n": 0}

    def poisoned(*args, **kwargs):
        calls["n"] += 1
        raise AssertionError("run_pass must not call read_governed_product")

    saved_seed = config.SIZING.seed
    saved_n_products = config.SIZING.n_products
    saved_n_tickets = config.SIZING.n_tickets
    config.SIZING.n_products = 120
    config.SIZING.n_tickets = 800
    config.SIZING.seed = 20261203

    # Fake the model seams so the pass makes no AWS call and runs fast.
    saved_chat = aws_run.bedrock.chat_answer
    saved_triage = aws_run.bedrock.triage_classify
    saved_refund = aws_run.bedrock.refund_decide

    def fchat(product, policy_text, question="Can I return this item?", cache=True):
        return ({"product_id": product.get("product_id", "?"), "return_class": "",
                 "refund_eligible": None, "answer_how": aws_run.bedrock.HOW_UNDETERMINED,
                 "message": "", "source_version": "v2"}, consumers.Usage())

    def ftriage(ticket, indexed_product, policy_index, cache=True):
        return "{}", consumers.Usage()

    def frefund(ticket, tool_product, policy_text, cache=True):
        return ({"ticket_id": ticket["ticket_id"], "product_id": ticket["product_id"],
                 "refund_approved": None, "answer_how": aws_run.bedrock.HOW_UNDETERMINED,
                 "reason": "", "tool_snapshot_version": "v2"}, consumers.Usage())

    try:
        aws_run.read_governed_product = poisoned  # type: ignore[assignment]
        aws_run.bedrock.chat_answer = fchat        # type: ignore[assignment]
        aws_run.bedrock.triage_classify = ftriage  # type: ignore[assignment]
        aws_run.bedrock.refund_decide = frefund    # type: ignore[assignment]
        v2 = source.generate(config.DATA_VERSION_AFTER)
        products = {p["product_id"]: p for p in v2.products}
        sample = aws_run.pick_sample(v2, 40)
        raised = False
        try:
            aws_run.run_pass(products, v2, sample, phase="no-read")
        except AssertionError:
            raised = True
    finally:
        aws_run.read_governed_product = saved  # type: ignore[assignment]
        aws_run.bedrock.chat_answer = saved_chat        # type: ignore[assignment]
        aws_run.bedrock.triage_classify = saved_triage  # type: ignore[assignment]
        aws_run.bedrock.refund_decide = saved_refund    # type: ignore[assignment]
        config.SIZING.seed = saved_seed
        config.SIZING.n_products = saved_n_products
        config.SIZING.n_tickets = saved_n_tickets

    check(not raised and calls["n"] == 0,
          "run_pass does not call read_governed_product (single read is the notebook's job)")


def main() -> int:
    print("test_one_governed_read: one governed read, source reported as sub|catalog|local")
    test_source_reporting_contract()
    test_run_pass_does_not_read_governed_product()
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all governed-read checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
