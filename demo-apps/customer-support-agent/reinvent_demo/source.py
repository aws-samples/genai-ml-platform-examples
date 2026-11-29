"""The single source of truth: AnyCompany support data, with the drift hinge built in.

Pure Python, deterministic under DEMO_SEED, no AWS. Produces the four datasets the
three consumers share:

    product_descriptions   what a product is + its RETURN CLASS (the routing hinge)
    return_policies         citable policy docs, one family per queue
    support_tickets         customer transcripts (the unstructured signal)
    customer_profiles       tier + history (structured features the refund agent uses)

THE HINGE. A product's return class (standard_30d | final_sale | hazmat_no_ship |
warranty_only) lives INSIDE its description text. The correct triage queue and the
correct refund decision for a ticket are partly a function of that class. So when
marketing rewrites a description and moves the product to a new class, the correct
answer for that product changes -- and a model that memorised the old text is now
wrong. That is the entire AIM363 argument, made mechanical:

    RAG chat      reads the live description  -> tracks the change      (stays right)
    fine-tune     trained on the old text     -> keeps the old class    (goes wrong)
    refund agent  looks up a snapshot         -> right iff snapshot fresh

`generate(version)` returns v1 (what everyone built on) or v2 (after the rewrite of
DESCRIPTIONS_REWRITTEN descriptions). The two versions differ ONLY in the return class
of the rewritten products and the description sentence that states it -- everything
else is identical, so any behaviour change is attributable to the rewrite alone.
"""

from __future__ import annotations

import hashlib
import json
import random
from dataclasses import dataclass

from . import config

# --------------------------------------------------------------------------
# Vocabulary
# --------------------------------------------------------------------------

CATEGORIES = ["footwear", "outerwear", "electronics", "home", "accessories"]
CHANNELS = ["email", "chat", "phone", "app"]
TIERS = ["standard", "gold", "platinum"]

PRODUCT_WORDS_A = ["Trail", "Summit", "Harbor", "Vector", "Aurora", "Cobalt", "Drift", "Ember", "Nimbus", "Slate"]
PRODUCT_WORDS_B = ["Runner", "Shell", "Speaker", "Kettle", "Pack", "Jacket", "Lamp", "Bottle", "Charger", "Mat"]

# How each return class reads in the description, and how it bends routing.
# The sentence is the ONLY place the class is stated -- a consumer that has not read
# the current description cannot know the current class.
CLASS_SENTENCE = {
    "standard_30d": "Eligible for free return or refund within 30 days of delivery.",
    "final_sale": "This item is FINAL SALE: no returns, exchanges, or refunds.",
    "hazmat_no_ship": "Contains a lithium battery; returns require a hazmat drop-off, not standard shipping.",
    "warranty_only": "No change-of-mind returns; covered only by a 2-year warranty claim.",
}

# A ticket that is fundamentally a "I want to return/refund this" intent routes
# DIFFERENTLY depending on the product's current return class. This map is the join
# between the unstructured description and the structured routing target.
RETURN_INTENT_ROUTING = {
    "standard_30d": ("returns_specialist", "RP"),   # ordinary refund path
    "final_sale": ("general_inquiry", "GP"),        # nothing to process -> explain policy
    "hazmat_no_ship": ("shipping_claims", "SP"),    # must be handled as a hazmat logistics case
    "warranty_only": ("tech_support_tier1", "TP"),  # convert to a warranty/technical claim
}

# Non-return intents route by the transcript itself, independent of product class.
POLICY_FAMILY = {
    "returns_specialist": ("RP", "Returns & Refunds"),
    "billing_tier2": ("BP", "Billing & Charges"),
    "tech_support_tier1": ("TP", "Technical Support"),
    "shipping_claims": ("SP", "Shipping & Claims"),
    "general_inquiry": ("GP", "General Service"),
}

# Ticket intents. "return_intent" is the class-sensitive one; the rest are stable.
INTENTS = ["return_intent", "billing", "tech", "shipping", "inquiry"]
STABLE_INTENT_QUEUE = {
    "billing": "billing_tier2",
    "tech": "tech_support_tier1",
    "shipping": "shipping_claims",
    "inquiry": "general_inquiry",
}

TEMPLATES = {
    "return_intent": [
        "i want to send back the {product}. it is not right for me and i would like my money back. order {order}",
        "please refund the {product} i bought {weeks} weeks ago, order {order}. it is unused in the box",
        "the {product} did not work out. how do i return it and get refunded? order {order}",
    ],
    "billing": [
        "i was charged twice for order {order}, both for the {product}. reverse the duplicate please",
        "the charge for the {product} on {order} is a different amount than the confirmation email",
    ],
    "tech": [
        "the {product} will not pair with the app. reset it {nth} times, still nothing. order {order}",
        "app crashes whenever i open settings for my {product}. phone is up to date",
    ],
    "shipping": [
        "tracking for {order} says delivered but the {product} never arrived. checked with neighbours",
        "the {product} showed up soaked, outer carton torn. order {order}, {weeks} weeks late",
    ],
    "inquiry": [
        "when will the {product} be back in stock? not urgent, just planning ahead",
        "does the {product} come in other colours this season?",
    ],
}

REPEAT_CUE = ("second", "third", "fourth")


@dataclass
class Source:
    version: str
    products: list[dict]
    policies: list[dict]
    tickets: list[dict]
    customers: list[dict]
    # ticket_id -> gold decision, computed against THIS version's product classes
    gold: dict[str, dict]
    # product_ids whose class changed between v1 and v2 (populated on v2)
    rewritten_ids: list[str]


# --------------------------------------------------------------------------
# Deterministic building blocks
# --------------------------------------------------------------------------


def _base_products(rng: random.Random, n: int) -> list[dict]:
    out = []
    for i in range(n):
        a, b = rng.choice(PRODUCT_WORDS_A), rng.choice(PRODUCT_WORDS_B)
        category = rng.choice(CATEGORIES)
        # v1 class, weighted so most products are ordinary returns.
        cls = rng.choices(config.RETURN_CLASSES, weights=[64, 14, 10, 12])[0]
        out.append(
            {
                "product_id": f"P-{10000 + i}",
                "name": f"{a} {b} {1000 + i}",
                "category": category,
                "season": rng.choice(["2026-SS", "2026-FW"]),
                "return_class": cls,
            }
        )
    return out


def _describe(product: dict) -> str:
    """The description text. The class sentence is the routing-relevant payload."""
    base = (
        f"The {product['name']} is a {product['category']} item for the "
        f"{product['season']} season. Built for everyday use."
    )
    return f"{base} {CLASS_SENTENCE[product['return_class']]}"


def _make_policies(rng: random.Random, n: int) -> list[dict]:
    families = list(POLICY_FAMILY.values())
    out = []
    for i in range(n):
        prefix, family = families[i % len(families)]
        pid = f"{prefix}-2026-{i + 1:02d}"
        sections = []
        for major in (1, 2, 3):
            for minor in (1, 2):
                sections.append(
                    {
                        "section": f"{major}.{minor}",
                        "heading": rng.choice(
                            ["Eligibility window", "Refund method", "Exchange vs refund",
                             "Evidence required", "Escalation thresholds", "Exceptions"]
                        ),
                        "body": (
                            f"Requests under {family.lower()} are handled within "
                            f"{rng.choice([3, 5, 7, 14])} business days. Final-sale items are "
                            f"not refundable. Hazmat returns require a drop-off."
                        ),
                    }
                )
        out.append({"policy_id": pid, "family": family, "title": f"{family} Policy {pid}", "sections": sections})
    return out


def _make_customers(rng: random.Random, n: int) -> list[dict]:
    out = []
    for i in range(n):
        out.append(
            {
                "customer_id": f"C-{50000 + i}",
                "tier": rng.choices(TIERS, weights=[70, 22, 8])[0],
                "lifetime_orders": rng.randint(1, 60),
                "prior_refunds_90d": rng.choices([0, 1, 2, 3], weights=[70, 18, 8, 4])[0],
            }
        )
    return out


def _policy_for(family: str, policies: list[dict], ticket_id: str) -> str:
    """Pick a citation deterministically FROM THE TICKET, not from a shared sequence.

    A shared sequential RNG would diverge for every ticket after the first whose queue
    changed between versions, cascading one real change into thousands of spurious
    citation diffs. Seeding per ticket keeps unaffected tickets byte-identical across
    versions, so the drift diff reflects only genuine class changes.
    """
    pols = [p for p in policies if p["family"] == family] or policies
    r = random.Random(f"{ticket_id}:{family}:{config.SIZING.seed}")
    pol = r.choice(pols)
    sec = r.choice(pol["sections"])["section"]
    return f"{pol['policy_id']}#{sec}"


def _make_tickets(
    rng: random.Random, products: list[dict], customers: list[dict], n: int
) -> list[dict]:
    tickets = []
    for i in range(n):
        tid = f"T-{100000 + i}"
        intent = rng.choices(INTENTS, weights=[38, 16, 18, 16, 12])[0]
        product = rng.choice(products)
        customer = rng.choice(customers)
        repeat = rng.choices([1, 2, 3], weights=[70, 22, 8])[0]
        weeks = rng.randint(1, 8)
        tmpl = rng.choice(TEMPLATES[intent])
        transcript = tmpl.format(
            product=product["name"],
            nth=REPEAT_CUE[min(repeat, 3) - 1],
            order=f"#A-{rng.randint(10000, 99999)}",
            weeks=weeks,
        )
        tickets.append(
            {
                "ticket_id": tid,
                "ticket_ts": f"2026-0{rng.randint(1, 9)}-{rng.randint(10, 28)}T{rng.randint(8, 20):02d}:00:00Z",
                "channel": rng.choice(CHANNELS),
                "intent": intent,
                "product_id": product["product_id"],
                "product_name": product["name"],
                "customer_id": customer["customer_id"],
                "customer_tier": customer["tier"],
                "repeat_contact_count": repeat,
                "weeks_since_order": weeks,
                "transcript": transcript,
            }
        )
    return tickets


def _priority(tier: str, repeat: int, queue: str, weeks: int) -> str:
    if queue == "general_inquiry":
        return "P4"
    sla_breach = weeks >= 6 or repeat >= 3
    if tier == "platinum" and sla_breach:
        return "P1"
    if repeat >= 2 or sla_breach or tier == "gold":
        return "P2"
    return "P3"


def _gold_for_ticket(t: dict, products_by_id: dict[str, dict], policies: list[dict]) -> dict:
    """The correct decision, computed against the CURRENT product classes.

    This is what makes drift measurable: recompute gold on v2 and the return-intent
    tickets for rewritten products get a new correct answer.
    """
    intent = t["intent"]
    product = products_by_id[t["product_id"]]
    cls = product["return_class"]

    if intent == "return_intent":
        queue, fam_prefix = RETURN_INTENT_ROUTING[cls]
        family = POLICY_FAMILY[queue][1]
        refund_eligible = cls == "standard_30d"
    else:
        queue = STABLE_INTENT_QUEUE[intent]
        family = POLICY_FAMILY[queue][1]
        refund_eligible = False

    priority = _priority(t["customer_tier"], t["repeat_contact_count"], queue, t["weeks_since_order"])
    citation = _policy_for(family, policies, t["ticket_id"])
    return {
        "ticket_id": t["ticket_id"],
        "product_id": t["product_id"],
        "return_class": cls,          # recorded so the drift diff is inspectable
        "queue": queue,
        "priority": priority,
        "policy_citation": citation,
        "refund_eligible": refund_eligible,
    }


# --------------------------------------------------------------------------
# Public: build a version
# --------------------------------------------------------------------------


def _rewrite_plan(products: list[dict], rng: random.Random, k: int) -> dict[str, str]:
    """Pick k products and assign each a NEW return class (marketing's rewrite).

    Only standard_30d and warranty_only products are moved -- moving a product TO
    final_sale or hazmat is the business-realistic change (a seasonal clearance, a
    battery reclassification) and it is the direction that makes a stale model
    dangerous: it keeps approving returns the new policy forbids.
    """
    movable = [p for p in products if p["return_class"] in ("standard_30d", "warranty_only")]
    rng.shuffle(movable)
    chosen = movable[:k]
    new_class = {}
    for p in chosen:
        # move toward a stricter class than the product had
        target = rng.choice(["final_sale", "hazmat_no_ship", "warranty_only"])
        if target == p["return_class"]:
            target = "final_sale"
        new_class[p["product_id"]] = target
    return new_class


def generate(version: str = config.DATA_VERSION_BEFORE) -> Source:
    """Build v1 (pre-rewrite) or v2 (post-rewrite) of the shared source.

    Both are derived from the same seed, so tickets, customers and policies are
    IDENTICAL across versions. The only difference is the return class (and its one
    description sentence) for the rewritten products.
    """
    rng = random.Random(config.SIZING.seed)
    products = _base_products(rng, config.SIZING.n_products)
    policies = _make_policies(rng, config.SIZING.n_policies)
    customers = _make_customers(rng, config.SIZING.n_customers)
    tickets = _make_tickets(rng, products, customers, config.SIZING.n_tickets)

    rewritten_ids: list[str] = []
    if version == config.DATA_VERSION_AFTER:
        # A dedicated RNG so the rewrite plan does not perturb anything generated above.
        plan = _rewrite_plan(products, random.Random(config.SIZING.seed + 1), config.DESCRIPTIONS_REWRITTEN)
        for p in products:
            if p["product_id"] in plan:
                p["return_class"] = plan[p["product_id"]]
        rewritten_ids = sorted(plan)

    # Attach the (version-specific) description text.
    for p in products:
        p["description"] = _describe(p)

    products_by_id = {p["product_id"]: p for p in products}
    gold = {t["ticket_id"]: _gold_for_ticket(t, products_by_id, policies) for t in tickets}

    return Source(
        version=version,
        products=products,
        policies=policies,
        tickets=tickets,
        customers=customers,
        gold=gold,
        rewritten_ids=rewritten_ids,
    )


def affected_tickets(v2: Source) -> list[str]:
    """Ticket ids whose correct answer changed because their product was rewritten.

    Only return-intent tickets on a rewritten product actually change, which is why
    the drift is subtle: it is a fraction of a fraction, invisible in an aggregate
    accuracy number until you look at the affected slice.
    """
    rewritten = set(v2.rewritten_ids)
    out = []
    for t in v2.tickets:
        if t["product_id"] in rewritten and t["intent"] == "return_intent":
            out.append(t["ticket_id"])
    return out


def refund_verdict_flipped(v1: Source, v2: Source) -> list[str]:
    """Return-intent ticket ids where the REFUND VERDICT changed, not merely the class.

    Narrower than `affected_tickets` on purpose, and both are needed.

    A rewritten product always changes the triage ROUTE, because the queue is keyed on the
    class, so `affected_tickets` is the right slice for triage accuracy. But the refund
    verdict is `class == REFUNDABLE_CLASS`, so a change between two non-refundable classes
    moves the class and leaves the verdict alone. Measured on the demo data: 500 rewritten
    products, 431 flip the verdict, 69 do not (`warranty_only` to `final_sale`, and
    `warranty_only` to `hazmat_no_ship`).

    Beat 1 shows one product answered two ways. Picking the first affected ticket landed on
    P-10582, a `warranty_only` to `hazmat_no_ship` change, so both apps said "not
    refundable" and the beat demonstrated two identical answers. This selector is what makes
    the example actually disagree.
    """
    before = {p["product_id"]: p["return_class"] for p in v1.products}
    after = {p["product_id"]: p["return_class"] for p in v2.products}
    rewritten = set(v2.rewritten_ids)
    out = []
    for t in v2.tickets:
        pid = t["product_id"]
        if pid not in rewritten or t["intent"] != "return_intent":
            continue
        was = before.get(pid) == config.REFUNDABLE_CLASS
        now = after.get(pid) == config.REFUNDABLE_CLASS
        if was != now:
            out.append(t["ticket_id"])
    return out


# --------------------------------------------------------------------------
# Materialise to disk (used by both the private copies and the governed product)
# --------------------------------------------------------------------------


def _policy_text(p: dict) -> str:
    lines = [p["title"], "=" * len(p["title"]), ""]
    for s in p["sections"]:
        lines += [f"{s['section']}  {s['heading']}", f"    {s['body']}", ""]
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Table layout -- THE ONE definition of where a structured table's parquet lives.
#
# Both sides of the contract read from here:
#   * write() below, which puts the parquet on disk (and upload_version mirrors that
#     tree into S3 verbatim), and
#   * aws._table_location(), which builds the Glue table's LOCATION.
#
# They used to derive the path independently and disagreed: the parquet was written
# flat as <version>/triage_labels.parquet while LOCATION pointed at
# <version>/tables/triage_labels/. Every AWS call still succeeded, so both Glue tables
# were happily registered over a prefix containing zero objects. Deriving both from
# these helpers makes that class of bug structurally impossible.
#
# A Glue LOCATION must contain ONLY that table's files, which is why each table gets
# its own directory rather than sharing the version root with the JSONL files.
# --------------------------------------------------------------------------

TABLE_NAMES = ("triage_labels", "customer_profiles")


def table_dir(name: str) -> str:
    """Directory holding exactly one table's parquet, relative to a version root."""
    return f"tables/{name}"


def table_relpath(name: str) -> str:
    """Path of a table's parquet, relative to a version root."""
    return f"{table_dir(name)}/{name}.parquet"


def _sha(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _require_parquet_deps():
    """Import pandas, checking pyarrow too, with an error that names the remedy.

    This is the first thing a new environment trips over, and the default failure is
    misleading: a bare ModuleNotFoundError from inside write(), several frames deep, in a
    repo whose test suite passed moments earlier. The reason is almost always that a
    Jupyter kernel is a DIFFERENT interpreter than the shell python3 -- so `pip install`
    in a terminal does not fix a notebook, and the same trap exists in a SMUS kernel.

    pyarrow is checked here rather than at to_parquet() time, so both missing
    dependencies are reported together instead of one after the other.
    """
    missing = []
    try:
        import pandas as pd
    except ModuleNotFoundError:
        pd = None
        missing.append("pandas")
    try:
        import pyarrow  # noqa: F401  (needed by DataFrame.to_parquet)
    except ModuleNotFoundError:
        missing.append("pyarrow")
    if missing:
        raise ModuleNotFoundError(
            f"{' and '.join(missing)} required to materialise the structured tables "
            f"(customer_profiles, triage_labels).\n"
            f"\n"
            f"  In a notebook, install into THIS KERNEL's interpreter:\n"
            f"      %pip install -r requirements.txt\n"
            f"\n"
            f"  From a shell, for the interpreter you will run with:\n"
            f"      python3 -m pip install -r requirements.txt\n"
            f"\n"
            f"  A Jupyter kernel is often a different interpreter than your shell python3, "
            f"so installing in a terminal may not fix a notebook. Check with:\n"
            f"      import sys; print(sys.executable)"
        )
    return pd


def write(src: Source, dest) -> dict:
    """Write a version to a directory in the shape it lands in S3 / a project.

    Returns a manifest with content hashes, so a consumer can record exactly which
    version and which bytes it ingested -- the freshness/lineage the governed product
    later makes automatic.
    """
    import pathlib

    pd = _require_parquet_deps()

    base = pathlib.Path(dest)
    (base / "policies").mkdir(parents=True, exist_ok=True)

    # unstructured: descriptions + policies + transcripts
    desc = base / "product_descriptions.jsonl"
    desc.write_text("\n".join(json.dumps({k: p[k] for k in
                    ("product_id", "name", "category", "season", "return_class", "description")})
                    for p in src.products))

    for p in src.policies:
        (base / "policies" / f"{p['policy_id']}.txt").write_text(_policy_text(p))

    tickets = base / "support_tickets.jsonl"
    tickets.write_text("\n".join(json.dumps(t) for t in src.tickets))

    # structured: customers + gold labels (the triage supervision + refund truth).
    # One directory per table so a Glue LOCATION holds only that table -- see the
    # table_dir/table_relpath note above.
    labels = list(src.gold.values())
    frames = {"customer_profiles": src.customers, "triage_labels": labels}
    for name in TABLE_NAMES:
        target = base / table_relpath(name)
        target.parent.mkdir(parents=True, exist_ok=True)
        pd.DataFrame(frames[name]).to_parquet(target, index=False)

    manifest = {
        "version": src.version,
        "seed": config.SIZING.seed,
        "counts": {
            "products": len(src.products),
            "policies": len(src.policies),
            "tickets": len(src.tickets),
            "customers": len(src.customers),
        },
        "rewritten_products": len(src.rewritten_ids),
        "hashes": {
            "product_descriptions": _sha([p["description"] for p in src.products]),
            "triage_labels": _sha(labels),
        },
    }
    (base / "manifest.json").write_text(json.dumps(manifest, indent=2, default=str))
    return manifest


def load_products_jsonl(path) -> dict[str, dict]:
    """Load product_descriptions.jsonl (as written by write()) into {product_id: product}.

    Used in aws mode to read the descriptions a consumer downloaded from the governed
    product, so the snapshot it reasons over is genuinely the governed bytes rather than
    a local regeneration.
    """
    import pathlib

    out = {}
    for line in pathlib.Path(path).read_text().splitlines():
        if line.strip():
            p = json.loads(line)
            out[p["product_id"]] = p
    return out


def policy_index(src: "Source") -> str:
    """Compact policy catalogue string for prompting -- id: family per policy."""
    return "\n".join(f"{p['policy_id']}: {p['family']}" for p in src.policies)
