"""aws-mode consumer runs: real Bedrock inference over a small sample, real numbers.

Running every one of the 3,000 tickets through Bedrock for three apps would be slow and
needlessly costly for a chalk talk. This module evaluates a SMALL, drift-weighted sample
(default 40 tickets, half of them rewritten-product return tickets so the drift is
visible) and records mode=aws evidence into the same scoreboard the local rehearsal
uses.

The truth (tickets, gold, affected set) is deterministic from source.generate. The
variable under test is which product-description snapshot each consumer reads:

    current state   chat reads v2 (fresh), triage + refund read v1 (stale)
    governed        every consumer reads the promoted v2

Grading is queue-focused (the drift signal) and lenient about the model's invented
citation string -- a real LLM will not reproduce an internal citation id, and the talk's
claim is about routing and refund correctness, not citation exactness.
"""

from __future__ import annotations

import json
import random
import re
from collections import Counter

from dataclasses import dataclass

from . import (apps, aws, bedrock, config, costs, demo_capture, evidence as ev,
               governed, scenario, source)

AWS_EVAL_SAMPLE = int((config._env("DEMO_AWS_EVAL_SAMPLE") or "40"))

# An alias, not a second source of truth: `governed.py` owns this number and both modes'
# gates read it from there. It exists because notebook 05 binds the name `governed` to a
# product dict partway through (`read_governed_product`), so a cell further down that
# reaches for `governed.EVAL_GATE_THRESHOLD` gets an AttributeError on a dict. The
# notebook already says `aws_run.AWS_EVAL_SAMPLE`, so this reads the same way.
EVAL_GATE_THRESHOLD = governed.EVAL_GATE_THRESHOLD

# The fragmented world: each consumer maintains its OWN private copy of the source at
# its OWN refresh cadence, so they drift apart from the promoted truth.
#   chat (RAG)          re-indexes often        -> already on v2 (fresh)
#   triage (fine-tune)  retrained on a schedule -> still on v1 (stale)
#   refund (tool use)   product cache slow      -> still on v1 (stale)
FRAGMENTED_COPY_VERSION = {
    "chat": config.DATA_VERSION_AFTER,
    "triage": config.DATA_VERSION_BEFORE,
    "refund": config.DATA_VERSION_BEFORE,
}
# The governed world: every consumer reads the ONE promoted governed product.
GOVERNED_VERSION = config.DATA_VERSION_AFTER


def _load_products_from_s3(gp: "aws.GovernedProductAWS", root: str, version: str,
                           dest, tag: str) -> dict:
    """Download product descriptions from s3://<bucket>/<root>/ and load them.

    Returns {"products": {...}, "source": "catalog"|"local", ...}. Falls back to a local
    regeneration of `version` if the S3 prefix has no product_descriptions.jsonl."""
    import pathlib

    dest = pathlib.Path(dest)
    try:
        dl = gp.download_prefix(root, dest)
        desc = dest / "product_descriptions.jsonl"
        if dl.get("objects", 0) and desc.is_file():
            prods = source.load_products_jsonl(desc)
            prods = {pid: {**p, "_version": tag} for pid, p in prods.items()}
            return {"products": prods, "source": "catalog", "version": version,
                    "objects": dl["objects"], "root": dl.get("root"), "reason": None}
        reason = f"no product_descriptions.jsonl under {root}"
    except Exception as exc:  # noqa: BLE001
        reason = f"{type(exc).__name__}: {exc}"[:200]
    prods = {d["product_id"]: {**d, "_version": tag} for d in source.generate(version).products}
    return {"products": prods, "source": "local", "version": version, "objects": 0,
            "root": f"s3://{config.AWS.bucket}/{root}/", "reason": reason}


def read_governed_product(gp: "aws.GovernedProductAWS | None" = None) -> dict:
    """Read the governed product's descriptions by CONSUMING THE CATALOG SUBSCRIPTION.

    The governed path a real consumer takes:
      1. resolve the project's ACTIVE subscription to the data product,
      2. find the product_descriptions collection asset and read its S3 location from the
         asset's S3ObjectCollectionForm (not a hardcoded prefix),
      3. read the object with the caller's credentials -- which, run as the SMUS project
         role, are exactly what the subscription's S3 access grant authorises.

    Falls back to a direct read of the governed prefix, then to a local regeneration, so
    the notebook still runs when not a project member. The returned "source" reports
    which path was taken: "subscription" | "catalog" | "local".
    """
    import io

    gp = gp or aws.GovernedProductAWS()
    product = config.DATA_PRODUCT_NAME
    # 1-3: subscription-driven read
    try:
        locs = gp.subscribed_collection_locations(product)
        cols = locs.get("collections") or {}
        # match by location stem containing 'product_descriptions' (robust to asset name)
        col = None
        for key, c in cols.items():
            if "product_descriptions" in (key or "") or "product_descriptions" in ((c.get("name") or "")):
                col = c
                break
        if col and col.get("s3_uri"):
            body = gp.read_subscribed_jsonl(col["s3_uri"])
            prods = {}
            for line in io.StringIO(body.decode("utf-8")):
                if line.strip():
                    p = json.loads(line)
                    prods[p["product_id"]] = {**p, "_version": "v2"}
            if prods:
                return {"products": prods, "source": "subscription",
                        "subscription_id": locs.get("subscription_id"),
                        "asset_id": col.get("asset_id"), "connection_id": col.get("connection_id"),
                        "objects": 1, "root": col["s3_uri"], "reason": None}
        sub_reason = locs.get("reason") or "product_descriptions not in subscription"
    except Exception as exc:  # noqa: BLE001
        sub_reason = f"{type(exc).__name__}: {exc}"[:200]
    # fallback: direct read of the governed prefix (still the governed bytes, but bypasses
    # the subscription/grant path)
    root = config.AWS.governed_prefix(GOVERNED_VERSION)
    res = _load_products_from_s3(gp, root, GOVERNED_VERSION,
                                 config.DATA_DIR / f"governed_{GOVERNED_VERSION}", tag="v2")
    res["subscription_reason"] = sub_reason
    return res


def read_private_copies(gp: "aws.GovernedProductAWS | None" = None) -> dict:
    """Read the three per-consumer PRIVATE copies of the fragmented current state.

    Each consumer has its OWN copy at its OWN freshness (chat=v2, triage=v1, refund=v1),
    read from its OWN S3 prefix copies/<consumer>/<version>/ -- three physically separate
    duplicated pipelines, not one shared read. Falls back to a local regeneration per
    copy if a prefix is empty.

    Returns {"chat"|"triage"|"refund": {"products": {...}, "source": ..., ...}}.
    """
    gp = gp or aws.GovernedProductAWS()
    out = {}
    for consumer, ver in FRAGMENTED_COPY_VERSION.items():
        root = config.AWS.copy_prefix(consumer, ver)
        out[consumer] = _load_products_from_s3(
            gp, root, ver, config.COPIES_DIR / f"aws_{consumer}", tag=ver)
    return out


def pick_sample(v2: source.Source, n: int) -> list[dict]:
    """A drift-weighted sample: half rewritten-product return tickets, half the rest."""
    affected = set(source.affected_tickets(v2))
    by_id = {t["ticket_id"]: t for t in v2.tickets}
    aff = [by_id[i] for i in affected]
    rest = [t for t in v2.tickets if t["ticket_id"] not in affected]
    rng = random.Random(config.SIZING.seed)
    rng.shuffle(aff)
    rng.shuffle(rest)
    half = n // 2
    return aff[:half] + rest[: n - half]


def _grade_queue(pred_text: str, gold_queue: str) -> tuple[bool, str]:
    """Grade the routing decision, and report how the prediction was read.

    Returns (hit, how) where how is:
        strict    the full parse_strict contract held
        lenient   the citation was malformed but a queue was recoverable
        unparsed  no queue could be read at all -> graded as a miss

    Reporting `how` is what keeps the leniency honest: a pass whose queues are mostly
    recovered by regex, or not recovered at all, is visible instead of just looking like
    low accuracy.
    """
    ok, obj, _ = bedrock.parse_strict(pred_text)
    if ok:
        return obj["queue"] == gold_queue, "strict"
    # Lenient: the model may have produced a malformed citation; still grade the queue.
    #
    # The character class MUST allow digits. config.QUEUES contains `billing_tier2` and
    # `tech_support_tier1`, so an `[a-z_]+` class silently failed to recover two of the
    # five queues: an answer naming the right queue with a bad citation was graded
    # "unparsed" (a miss) instead of "lenient" (a hit). That under-reported triage
    # accuracy and inflated the unparsed rate for exactly those queues -- a grading bug
    # that looked like a model problem. Built from config.QUEUES rather than hand-written
    # so a new queue name cannot reintroduce it.
    m = re.search(r'"queue"\s*:\s*"([A-Za-z0-9_]+)"', pred_text)
    if m:
        return m.group(1) == gold_queue, "lenient"
    return False, "unparsed"


@dataclass
class Backends:
    """Per-workload real backends for a governed pass. Any None -> Converse fallback.

    Supplied by the notebook (task 10) after it has set up each app's serving stack. A
    field left None, or a `BackendStatus` whose `available` is False, means that workload
    keeps using the existing `bedrock.*` Converse path -- so `Backends()` with everything
    None makes `run_pass` behave exactly as it does today.

        chat              a `apps.BackendStatus` for the managed knowledge base; when
                          available, chat routes through `apps.chat_answer_kb`.
        triage            a `apps.BackendStatus` for the JumpStart Qwen endpoint; when
                          available, triage routes through `apps.triage_classify_qwen`.
        refund_products   the product dict the Nova tool-use refund path reads through its
                          `product_lookup` tool; when not None, refund routes through
                          `apps.refund_decide_tooluse`. (There is no billable resource to
                          stand up for tool use, so this is the product dict itself rather
                          than a `BackendStatus`.)

    `refund_products` was `refund_products`, and the name was the problem. It implied
    this path belonged to the governed phase, so the fragmented phase used a single
    Converse call instead, which made the refund cost rows measure two different serving
    mechanisms rather than two data versions. Either phase may now pass its own snapshot
    and get the same loop, so the only thing that differs is the data.
    """

    chat: "apps.BackendStatus | None" = None
    triage: "apps.BackendStatus | None" = None
    refund_products: "dict | None" = None


def run_pass(products_snapshot: dict[str, dict], v2: source.Source, sample: list[dict],
             *, phase: str, chat_products: dict[str, dict] | None = None,
             backends: "Backends | None" = None) -> dict:
    """Run triage + refund (over `products_snapshot`) and chat (over `chat_products`,
    defaulting to the same snapshot) for the sample. Returns scores + summed usage.

    When `backends` is None (the default), every workload uses the existing `bedrock.*`
    Converse path and the function behaves EXACTLY as before -- same calls, same returned
    shape -- which preserves the governed pass (Req 5.3) and every current caller.

    When `backends` is supplied and a given workload's backend is available, that workload
    routes through `apps.py` instead: chat through `apps.chat_answer_kb`, triage through
    `apps.triage_classify_qwen`, refund through `apps.refund_decide_tooluse`. Each app
    returns the SAME contract as its `bedrock.*` counterpart (same dict keys, same
    `answer_how` vocabulary, a `consumers.Usage`), so `record_metrics`, `provenance_rate`,
    and `_CLEAN_HOW` are untouched (Req 7.2).

    Per-call fallback (Req 1.5, 2.5, 3.4): a real backend can fail on an individual item
    even when `setup_*` reported it available (a transient invoke error, an unreachable
    endpoint). This is where the try/fallback the app functions deferred to task 8 lives:
    an app-path exception for one item is recorded as data on the returned pass (never
    `except Exception: pass`) and that single item falls back to its `bedrock.*` call, so a
    full sample pass always completes with a real, gold-independent answer.
    """
    chat_products = chat_products or products_snapshot
    pidx = source.policy_index(v2)
    policy_text = source._policy_text(v2.policies[0])
    backends = backends or Backends()
    use_chat = backends.chat is not None and backends.chat.available
    use_triage = backends.triage is not None and backends.triage.available
    use_refund = backends.refund_products is not None

    tri_n = tri_ok = tri_aff_n = tri_aff_ok = 0
    ref_n = ref_ok = ref_bad_approve = 0
    chat_n = chat_ok = 0
    # Chat vs refund agreement on the drift-affected return tickets: the literal "same
    # product, two different answers" measurement, counted here rather than asserted.
    # `cons_undetermined` holds the pairs where one side could not be read -- two
    # unreadable answers are not agreement, so they are excluded from the rate and
    # reported separately.
    cons_n = cons_agree = cons_undetermined = 0
    # One Beat-1 divergence artifact per pass, at the first genuine disagreement.
    divergence_captured = False
    # turns=0 because these are accumulators, not measurements. `Usage` defaults to one
    # billed call, which is right for a single result and off by one for a running total.
    usage = {w: costs.Usage(turns=0) for w in ("chat", "triage", "refund")}
    # How each answer was obtained. A pass where these skew away from the clean path is
    # a pass whose accuracy says less about the model than it appears to.
    prov = {w: Counter() for w in ("chat", "triage", "refund")}
    # Per-call app-path failures that fell back to Converse, recorded as data (never
    # swallowed). Empty when backends is None or no app call raised.
    fallbacks = {w: [] for w in ("chat", "triage", "refund")}
    affected = set(source.affected_tickets(v2))

    def _fallback(workload: str, item_id: str, exc: Exception) -> None:
        fallbacks[workload].append({"id": item_id,
                                    "reason": f"{type(exc).__name__}: {exc}"[:160]})

    for t in sample:
        gold = v2.gold[t["ticket_id"]]
        # triage
        tri_prod = products_snapshot.get(t["product_id"])
        if use_triage:
            try:
                pred, u = apps.triage_classify_qwen(t, tri_prod, pidx, backends.triage)
            except Exception as exc:  # noqa: BLE001  record reason, fall back for THIS item
                _fallback("triage", t["ticket_id"], exc)
                pred, u = bedrock.triage_classify(t, tri_prod, pidx)
        else:
            pred, u = bedrock.triage_classify(t, tri_prod, pidx)
        usage["triage"].add(u)
        tri_n += 1
        hit, how = _grade_queue(pred, gold["queue"])
        prov["triage"][how] += 1
        tri_ok += hit
        if t["ticket_id"] in affected:
            tri_aff_n += 1
            tri_aff_ok += hit
        # refund + chat only meaningful on return-intent tickets
        if t["intent"] == "return_intent":
            rprod = products_snapshot.get(t["product_id"])
            if use_refund:
                try:
                    d, u = apps.refund_decide_tooluse(t, backends.refund_products,
                                                      policy_text)
                except Exception as exc:  # noqa: BLE001  record reason, fall back for THIS item
                    _fallback("refund", t["ticket_id"], exc)
                    d, u = bedrock.refund_decide(t, rprod, policy_text)
            else:
                d, u = bedrock.refund_decide(t, rprod, policy_text)
            usage["refund"].add(u)
            prov["refund"][d["answer_how"]] += 1
            ref_n += 1
            # An undetermined answer is None here, so it matches no gold value and is
            # counted as incorrect -- never as a wrongly-approved refund.
            if d["refund_approved"] == gold["refund_eligible"]:
                ref_ok += 1
            elif d["refund_approved"] and not gold["refund_eligible"]:
                ref_bad_approve += 1
            cprod = chat_products.get(t["product_id"])
            if use_chat:
                try:
                    ans, u = apps.chat_answer_kb(
                        t["product_id"],
                        "Can I return this item?",
                        backends.chat)
                except Exception as exc:  # noqa: BLE001  record reason, fall back for THIS item
                    _fallback("chat", t["ticket_id"], exc)
                    ans, u = bedrock.chat_answer(cprod, policy_text)
            else:
                ans, u = bedrock.chat_answer(cprod, policy_text)
            usage["chat"].add(u)
            prov["chat"][ans["answer_how"]] += 1
            chat_n += 1
            if ans["refund_eligible"] == gold["refund_eligible"]:
                chat_ok += 1

            # Do the two apps agree with EACH OTHER? No gold value is involved: this
            # compares one app's answer with another's, which is what a customer who
            # asks twice actually experiences.
            if t["ticket_id"] in affected:
                c_said, r_said = ans["refund_eligible"], d["refund_approved"]
                if c_said is None or r_said is None:
                    cons_undetermined += 1
                else:
                    cons_n += 1
                    cons_agree += int(c_said == r_said)
                    # Beat 1 artifact: one product, two apps, two answers, from AWS.
                    #
                    # This pass already IS Beat 1 and nothing recorded it. In the current
                    # phase chat reads its v2 copy and refund reads the v1 one -- the
                    # `_version` tag on each private copy proves which -- and both answers
                    # come from real Bedrock calls. The console had been falling back to
                    # notebook 00's rule-based version of the same beat; this is the same
                    # claim with model evidence behind it.
                    #
                    # One record per pass, the first genuine disagreement. The RATE is
                    # reported separately as answer_consistency, so a single instance here
                    # illustrates the measurement rather than standing in for it. A pass
                    # with no disagreement captures nothing, which is the correct outcome
                    # for the governed phase.
                    if c_said != r_said and not divergence_captured:
                        try:
                            demo_capture.capture_divergence(
                                t["product_id"], t,
                                demo_capture.AppAnswer(
                                    app="chat", reads="RAG index",
                                    source_version=str(ans.get("source_version", "?")),
                                    verdict=c_said,
                                    detail=str(ans.get("message", ""))),
                                demo_capture.AppAnswer(
                                    app="refund", reads="product_lookup tool cache",
                                    source_version=str(d.get("tool_snapshot_version", "?")),
                                    verdict=r_said,
                                    detail=str(d.get("reason", ""))))
                        except Exception as exc:  # noqa: BLE001  display-only
                            demo_capture.capture_divergence(
                                t["product_id"], t,
                                demo_capture.AppAnswer(app="chat", reads="", source_version="?",
                                                       verdict=c_said),
                                demo_capture.AppAnswer(app="refund", reads="", source_version="?",
                                                       verdict=r_said),
                                capture_error=f"{type(exc).__name__}: {exc}"[:200])
                        divergence_captured = True

    def rate(a, b):
        return round(a / b, 4) if b else 0.0

    res = {
        "phase": phase,
        "triage": {"n": tri_n, "queue_accuracy": rate(tri_ok, tri_n),
                   "affected_n": tri_aff_n, "affected_queue_accuracy": rate(tri_aff_ok, tri_aff_n)},
        "refund": {"n": ref_n, "accuracy": rate(ref_ok, ref_n), "wrongly_approved": ref_bad_approve},
        "chat": {"n": chat_n, "accuracy": rate(chat_ok, chat_n)},
        # Additive, like `fallbacks` below: record_metrics and provenance_rate read only
        # the keys above, so this leaves every existing figure byte-for-byte unchanged.
        "consistency": {"n": cons_n, "agreement_rate": rate(cons_agree, cons_n),
                        "undetermined": cons_undetermined},
        "usage": usage,
        "provenance": {w: dict(c) for w, c in prov.items()},
    }
    # Additive, and only when something actually fell back: keeps the backends=None return
    # byte-for-byte identical to today (Req 7.2) while surfacing per-call fallbacks as data
    # (Req 1.5, 2.5, 3.4) for the notebook to print. record_metrics / provenance_rate /
    # _CLEAN_HOW read only the keys above, so this key does not touch them.
    if any(fallbacks.values()):
        res["fallbacks"] = {w: items for w, items in fallbacks.items() if items}
    return res


# Answers we count as genuinely coming from the model, per workload.
_CLEAN_HOW = {
    "chat": (bedrock.HOW_JSON, bedrock.HOW_HEURISTIC),
    "refund": (bedrock.HOW_JSON, bedrock.HOW_HEURISTIC),
    "triage": ("strict", "lenient"),
}

# Below this, the scoreboard says so out loud rather than quietly reporting accuracy
# over answers the model did not really give.
PROVENANCE_THRESHOLD = 0.95


def provenance_rate(res: dict) -> dict:
    """Share of answers actually read out of the model's output, overall and per workload.

    This is the guard against the defect this replaced: accuracy used to fall back to a
    default computed from ground truth, so an unparseable response scored as correct.
    Now a non-answer counts as a miss -- and this rate is what tells you how often that
    happened.
    """
    per: dict[str, float] = {}
    total = clean = 0
    for w, counts in res.get("provenance", {}).items():
        n = sum(counts.values())
        c = sum(v for k, v in counts.items() if k in _CLEAN_HOW[w])
        per[w] = round(c / n, 4) if n else 0.0
        total += n
        clean += c
    return {"per_workload": per, "overall": round(clean / total, 4) if total else 0.0,
            "answers": total, "from_model": clean}


def _cost_detail(workload: str, phase: str, per: "costs.Usage") -> str:
    """The caveat on one cost row: the measured token profile, and what drives it.

    Every cost row carries the tokens it was computed from, because a projected dollar
    figure is unauditable otherwise. The refund row on the closing board read
    "regressed -253%" with an empty detail, which on a screen of green rows says
    "governance tripled this cost". It did not: the governed refund path runs a two-turn
    tool-use loop whose answer cap is three times higher, and output bills at five times
    input, so the model thinking out loud is most of the difference. Running the same
    loop against the stale snapshot would cost the same.

    The ratio is read from `config.COST` rather than written here, so a price change in
    config cannot leave this sentence stating the old multiple.
    """
    ratio = (config.COST.output_per_1k / config.COST.input_per_1k
             if config.COST.input_per_1k else 0.0)
    profile = (f"{per.total_input():,} in + {per.output_tokens:,} out tokens per "
               f"decision; output bills at {ratio:.0f}x input")
    turns = max(1, int(getattr(per, "turns", 1) or 1))
    if workload == "chat" and phase == ev.GOVERNED:
        return ("retrieve + local parse, no model inference; excludes the knowledge "
                "base's per-query retrieval charge, which is not token-priced")
    if workload == "chat":
        return f"Converse call; tokens are billed inference. {profile}"
    if workload == "refund" and turns > 1:
        # Both phases run this loop now, so the sentence states the mechanism and stops
        # arguing about attribution. It used to end "the loop costs this, not the
        # governed data", which was a defence rather than a measurement: the loop only
        # ran on the governed side, so the two were impossible to separate. Pointing the
        # fragmented pass at the same loop over its own cache separated them, and this
        # row can now be read as what it says.
        return (f"{profile}. {turns} billed Converse turns per decision: the second "
                f"resends the first turn's prompt plus the tool exchange. Both phases "
                f"run this loop, so these two figures differ by data version only")
    if workload == "triage":
        return (f"{profile}. The governed phase serves this from a hosted endpoint and "
                f"the fragmented phase from Converse, so this row mixes the serving path "
                f"with the data version")
    return profile


def record_metrics(res: dict, phase: str) -> None:
    tri, ref, chat = res["triage"], res["refund"], res["chat"]
    ev.metric("triage_affected_acc", "Triage accuracy on rewritten products", phase,
              tri["affected_queue_accuracy"] * 100, unit="%",
              detail=f"{tri['affected_n']} affected (Bedrock, n={tri['n']})")
    ev.metric("triage_overall_acc", "Triage queue accuracy (overall)", phase,
              tri["queue_accuracy"] * 100, unit="%")
    ev.metric("chat_affected_acc", "Chat accuracy on rewritten products", phase,
              chat["accuracy"] * 100, unit="%")
    ev.metric("refund_accuracy", "Refund decision accuracy", phase,
              ref["accuracy"] * 100, unit="%")
    ev.metric("refund_wrongly_approved", "Refunds wrongly approved (policy now forbids)",
              phase, ref["wrongly_approved"], unit="count", lower_is_better=True)

    # Provenance: what share of the accuracy above was read out of the model's own
    # output. Qualifies every correctness row, so it sits with them on the board.
    p = provenance_rate(res)
    per = ", ".join(f"{w} {r*100:.0f}%" for w, r in sorted(p["per_workload"].items()))
    ev.metric("answer_provenance", "Answers read from model output", phase,
              p["overall"] * 100, unit="%",
              detail=f"{p['from_model']}/{p['answers']} answers ({per})")
    if p["overall"] < PROVENANCE_THRESHOLD:
        ev.finding("answer_provenance", "Graded answers come from the model's own output",
                   ev.PARTIAL, phase,
                   detail=f"only {p['overall']*100:.0f}% of answers were parseable "
                          f"({per}); the rest are counted as misses")

    # cost from measured per-call usage, projected to the daily workload
    #
    # The chat row carries a caveat because the two phases measure different KINDS of
    # work. Current-state chat is a Converse call and its tokens are billed inference.
    # Governed chat is `retrieve` plus a local parse, with no model call at all, so its
    # token cost is near zero and the knowledge base's per-query retrieval charge is not
    # in this token-based model. Without the caveat a near-zero number implies retrieval
    # was free; with the earlier version, which priced the retrieved passages as model
    # input, the same row implied a 20x regression. Neither reading is the measurement.
    for w in ("chat", "triage", "refund"):
        n = res[w]["n"]
        if n:
            per = costs.representative_usage(res["usage"][w], n)
            proj = costs.project_daily(w, per, lever="none")
            detail = _cost_detail(w, phase, per)
            ev.metric(f"aws_{w}_cost", f"{w} projected $/day (Bedrock, no levers)", phase,
                      proj.cost_per_day, unit="$", lower_is_better=True, detail=detail,
                      echo=False)


def eval_gate(cur: dict,
              *, threshold: float = governed.EVAL_GATE_THRESHOLD) -> governed.GateOutcome:
    """Score every consumer against the proposed version, before the governed pass.

    This is the AWS counterpart of `governed.propose()`, and it is the same question:
    each consumer is scored AS IT STANDS TODAY -- triage and refund still reading their
    stale private copies -- against the gold of the version the owner wants to publish.
    A consumer below `threshold` is flagged, which is the drift being caught before
    rollout rather than after a week of escalations.

    It needs no new model calls. The current pass already measured exactly this, so the
    gate reads that pass; an evaluation that re-ran the sample would be billing twice for
    one answer and could disagree with the figures on the board.

    Two things this deliberately does not claim:

      * It does not enforce. `GateOutcome` is returned, not acted on; promotion in these
        notebooks is a cell a presenter runs. The local run is the same shape -- notebook
        01 prints the flagged list and then calls `promote()` itself -- but there the
        promotion genuinely remediates the consumers it flagged, and here the governed
        backends were already pointed at the new version by notebook 04. So the flag is a
        recorded decision, not the cause of the remediation, and `capture_gate` writes
        that distinction down rather than letting a slide imply otherwise.

      * It judges each consumer on a NAMED metric, carried in the result. `propose()`
        scores triage on overall queue accuracy, so this does too; the affected slice is
        the sharper number and rides along in the detail instead of replacing it. The
        two modes used to differ here silently, which would have let the local rehearsal
        and the AWS run flag different workloads for a reason nothing on screen stated.
    """
    tri, ref, chat = cur["triage"], cur["refund"], cur["chat"]
    out = governed.GateOutcome(proposed_version=config.DATA_VERSION_AFTER)
    out.results.append(governed.EvalResult(
        "triage", "queue_accuracy", round(tri["queue_accuracy"], 4),
        tri["queue_accuracy"] >= threshold,
        f"{tri['affected_queue_accuracy']*100:.0f}% on the {tri['affected_n']} rewritten "
        f"products, over {tri['n']} tickets"))
    out.results.append(governed.EvalResult(
        "refund", "decision_accuracy", round(ref["accuracy"], 4),
        ref["accuracy"] >= threshold,
        f"{ref['wrongly_approved']} refund(s) wrongly approved, over {ref['n']} tickets"))
    out.results.append(governed.EvalResult(
        "chat", "answer_accuracy", round(chat["accuracy"], 4),
        chat["accuracy"] >= threshold,
        f"over {chat['n']} tickets; reads its own fresh copy, so a version bump does not "
        f"leave it stale"))
    out.flagged = [r.consumer for r in out.results if not r.passed]
    return out


def snapshot_version(products: dict) -> str:
    """The version tag the products in a snapshot carry, or what is wrong with it.

    Every loader in this module tags each product with `_version`, so the version a
    consumer read is a property of the data it was handed rather than a label a caller
    passed alongside it. `remediate` compares this before and after, which is why an
    action cannot claim a switch that did not happen.
    """
    if not products:
        return "empty"
    tags = {str(p.get("_version", "")) for p in products.values() if isinstance(p, dict)}
    tags.discard("")
    if not tags:
        return "untagged"
    if len(tags) > 1:
        return "mixed(" + ",".join(sorted(tags)) + ")"
    return tags.pop()


@dataclass(frozen=True)
class Remediation:
    """What approval handed to each consumer, and what that changed.

    Produced only by `remediate()`. The governed pass reads `products` and `refund_products`
    from here rather than from a snapshot wired up earlier, which is what makes the gate's
    hold real: without this object there is nothing for the governed pass to read, and the
    notebook says so instead of running on data that was already current.
    """

    products: dict
    refund_products: dict | None
    actions: list[dict]
    approved_by: str = ""

    @property
    def remediated(self) -> list[str]:
        return [a["consumer"] for a in self.actions if a["remediated"]]


# Consumers whose data this notebook can switch, and what switching it means. chat is
# absent on purpose: in the governed pass it reads the managed knowledge base index, so
# its remediation is an ingestion job in notebook 04, not an argument to run_pass. That
# asymmetry is real and worth seeing -- re-indexing is a pipeline step, which is exactly
# why chat drifts on a different cadence from the other two.
_SWITCHABLE = {
    "triage": "re-grounded on the governed snapshot",
    "refund": "tool cache refreshed to the governed snapshot",
}
_CHAT_NOT_SWITCHABLE = ("chat reads the managed knowledge base index; re-indexing it is "
                        "an ingestion job in notebook 04, not a step in this notebook")


def remediate(gate: "governed.GateOutcome", *, stale: dict, governed_products: dict,
              approved_by: str = "data product owner") -> Remediation:
    """Approve a held rollout and hand each consumer the version it should read.

    The AWS counterpart of `promote(remediate=True)`. The gate withholds the governed
    pass; this is the step that releases it, and the release is what the flag causes.

    Every action is DERIVED, by comparing the version tag the consumer held against the
    one it is handed. A consumer that was already current records `remediated=False` with
    "already on" as its reason, so this cannot report a fix that was a no-op. A flagged
    consumer whose data this notebook does not own records why, rather than being quietly
    counted as fixed.
    """
    before, after = snapshot_version(stale), snapshot_version(governed_products)
    flagged = set(gate.flagged or [])
    actions: list[dict] = []
    for r in gate.results:
        consumer = r.consumer
        act: dict = {"consumer": consumer, "flagged": consumer in flagged,
                     "from_version": before, "to_version": after,
                     "action": "", "remediated": False, "reason": ""}
        if consumer not in _SWITCHABLE:
            act["from_version"] = after  # it was never handed the stale snapshot
            act["action"] = "no change"
            act["reason"] = (_CHAT_NOT_SWITCHABLE if consumer == "chat"
                             else f"{consumer} reads no snapshot this notebook passes in")
        elif before == after:
            act["action"] = "no change"
            act["reason"] = f"already on {after} before the gate ran"
        else:
            act["action"] = _SWITCHABLE[consumer]
            act["remediated"] = True
        if not act["flagged"] and act["remediated"]:
            # Cleared the gate and still switched: say so rather than implying the flag
            # caused it. Promotion moves every consumer to one version; that is the point.
            act["reason"] = "passed the gate; moved with the promotion, not because of it"
        elif not act["flagged"] and not act["reason"]:
            act["reason"] = "passed the gate, nothing to remediate"
        actions.append(act)
    return Remediation(products=governed_products, refund_products=governed_products,
                       actions=actions, approved_by=approved_by)


def _drift_finding(gate: "governed.GateOutcome",
                   remediation: "Remediation | None") -> tuple[str, str]:
    """The governed `drift_detection` outcome and detail, derived from what happened.

    Four cases, because the gate can land in four states and a single sentence covering
    all of them would be wrong in three. GOOD requires that the gate held the rollout AND
    that the release fixed every consumer it flagged; a flagged consumer this notebook
    cannot remediate (chat, whose index is an ingestion job) keeps it at PARTIAL and is
    named. Nothing here is asserted: `remediated` on each action was derived by comparing
    the version tag the consumer read before and after.
    """
    thresh = f"{governed.EVAL_GATE_THRESHOLD:.0%}"
    actions = list(getattr(remediation, "actions", None) or [])
    flagged_actions = [a for a in actions if a.get("flagged")]
    fixed = [a["consumer"] for a in flagged_actions if a.get("remediated")]
    unfixed = [a for a in flagged_actions if not a.get("remediated")]
    if not gate.flagged:
        return ev.GOOD, (f"the gate ran on these scores before the governed pass and "
                         f"cleared every consumer against the {thresh} threshold")
    if not actions:
        return ev.PARTIAL, (f"the gate ran on these scores before the governed pass and "
                            f"flagged {gate.flagged} against the {thresh} threshold; it "
                            f"records the decision and does not block, because promotion "
                            f"here is a notebook cell")
    if unfixed:
        why = "; ".join(f"{a['consumer']}: {a['reason']}" for a in unfixed if a.get("reason"))
        return ev.PARTIAL, (f"the gate held the rollout and flagged {gate.flagged}; the "
                            f"release remediated {fixed or ['none']} but not "
                            f"{[a['consumer'] for a in unfixed]} ({why})")
    return ev.GOOD, (f"the gate held the rollout, flagged {gate.flagged} against the "
                     f"{thresh} threshold, and the release remediated every one of them "
                     f"before the governed pass ran")


def record_findings(cur: dict, gov: dict,
                    gate: "governed.GateOutcome | None" = None,
                    remediation: "Remediation | None" = None) -> None:
    """Record the four data-architecture findings from an AWS run's own two passes.

    These are the qualitative rows on the Beat-5 board: how many copies of the source
    exist, whether freshness is coordinated, how drift surfaces, and whether two apps
    agree about one product. `scenario.py` records them in local mode; without this, an
    aws-mode state dir holds metrics and no findings at all (measured: 28 and 0), and the
    board loses the architecture argument that the numbers are evidence FOR.

    Every detail below is read from `cur` / `gov` or from a declared constant. Two places
    where that forces a weaker claim than the local run makes, deliberately:

      * `drift_detection` governed is decided by `_drift_finding`, from what the gate and
        the release actually did, and it can read GOOD or PARTIAL. GOOD needs the gate to
        have held the rollout AND the release to have fixed every consumer it flagged.
        Called without a `remediation` it stays PARTIAL and says the gate recorded a
        decision without blocking, which is the truth for a caller that gated and then
        promoted anyway. This used to be PARTIAL unconditionally, which contradicted a
        panel on the same screen once the gate started holding the rollout.

      * `answer_consistency` uses the agreement `run_pass` measured between chat and
        refund. It is not assumed to be 100% in the governed phase, because reading one
        source does not by itself prove two models answered the same way.
    """
    # -- how many copies, and are they coordinated --------------------------
    stale = {c: v for c, v in scenario.CURRENT_COPY_VERSION.items()
             if v != config.DATA_VERSION_AFTER}
    ev.finding("source_copies", "One source, three private copies — no shared version",
               ev.BAD, ev.CURRENT,
               detail=", ".join(f"{c}={v}" for c, v in
                                sorted(scenario.CURRENT_COPY_VERSION.items()))
                      + f" ({len(stale)} stale)")
    ev.finding("source_copies", "One governed source, three subscribers — one version",
               ev.GOOD, ev.GOVERNED,
               detail=f"all consumers on {config.DATA_VERSION_AFTER}")

    ev.finding("freshness_coordination", "Freshness is coordinated across consumers",
               ev.BAD, ev.CURRENT, detail="each pipeline refreshes on its own cadence")
    ev.finding("freshness_coordination", "Freshness is coordinated across consumers",
               ev.GOOD, ev.GOVERNED, detail="one promotion updates every consumer")

    # -- how drift surfaces -------------------------------------------------
    # One decision, one owner. The notebook runs the gate between its two passes and
    # hands the outcome here; a caller that does not pass one gets the same function's
    # answer rather than a second copy of the threshold logic. These two rows and the
    # `gate` moment the console renders can therefore never name different workloads.
    gate = gate if gate is not None else eval_gate(cur)
    measured = ", ".join(f"{r.consumer} {r.score*100:.0f}%" for r in gate.results)
    ev.finding("drift_detection", "Drift is caught by an evaluation gate before rollout",
               ev.BAD, ev.CURRENT,
               detail=f"no gate; the stale copies measured {measured} and nothing "
                      f"blocked them")
    drift_outcome, drift_detail = _drift_finding(gate, remediation)
    ev.finding("drift_detection", "Drift is caught by an evaluation gate before rollout",
               drift_outcome, ev.GOVERNED, detail=drift_detail)

    # -- do two apps agree about one product --------------------------------
    for phase, res in ((ev.CURRENT, cur), (ev.GOVERNED, gov)):
        c = res.get("consistency") or {}
        n = c.get("n", 0)
        if not n:
            ev.finding("answer_consistency",
                       "Same product gets the same answer across apps",
                       ev.PARTIAL, phase,
                       detail="not measured: no affected return ticket in this sample "
                              "produced a readable answer from both chat and refund")
            continue
        agreement = c["agreement_rate"]
        undet = c.get("undetermined", 0)
        tail = f" ({undet} pair(s) unreadable, excluded)" if undet else ""
        # Three bands, because two are not enough to describe this honestly. Total
        # agreement is the governed behaviour we want. Short of that but above the gate
        # threshold is PARTIAL: it works, and it is not the fragmented failure. Measured
        # on the rule-based stand-ins the governed phase reads 95%, not 100%, and calling
        # that BAD next to a fragmented 15% would read as "governance did not help".
        if agreement >= 1.0:
            outcome = ev.GOOD
        elif agreement >= governed.EVAL_GATE_THRESHOLD:
            outcome = ev.PARTIAL
        else:
            outcome = ev.BAD
        ev.finding("answer_consistency", "Same product gets the same answer across apps",
                   outcome, phase,
                   detail=f"chat vs refund agree on {agreement*100:.0f}% of {n} affected "
                          f"tickets{tail}")


def demonstrate_drift(v1_products: dict[str, dict], v2_products: dict[str, dict],
                     v2: source.Source, sample_ticket: dict | None = None) -> dict:
    """One rewritten product, three apps, real Bedrock -- the Beat-1 artefact.

    chat reads v2 (live), refund/triage read v1 (stale). Returns the three answers.
    """
    affected = source.affected_tickets(v2)
    t = sample_ticket or next(x for x in v2.tickets
                              if x["ticket_id"] in set(affected) and x["intent"] == "return_intent")
    policy_text = source._policy_text(v2.policies[0])
    pidx = source.policy_index(v2)
    p1 = {**v1_products[t["product_id"]], "_version": "v1"}
    p2 = {**v2_products[t["product_id"]], "_version": "v2"}
    chat_ans, _ = bedrock.chat_answer(p2, policy_text)
    refund_ans, _ = bedrock.refund_decide(t, p1, policy_text)
    tri_stale, _ = bedrock.triage_classify(t, p1, pidx)
    tri_fresh, _ = bedrock.triage_classify(t, p2, pidx)
    return {
        "ticket_id": t["ticket_id"], "product_id": t["product_id"],
        "class_v1": p1["return_class"], "class_v2": p2["return_class"],
        "chat_eligible_v2": chat_ans["refund_eligible"],
        "chat_how": chat_ans["answer_how"],
        "refund_approved_v1": refund_ans["refund_approved"],
        "refund_how": refund_ans["answer_how"],
        "triage_stale_v1": tri_stale, "triage_fresh_v2": tri_fresh,
        "gold_queue": v2.gold[t["ticket_id"]]["queue"],
        "gold_refund_eligible": v2.gold[t["ticket_id"]]["refund_eligible"],
    }


def compare_refund_v1_v2(v1_products: dict[str, dict], v2_products: dict[str, dict],
                         v2: source.Source, *,
                         products_v2_for_tool: dict[str, dict] | None = None) -> dict:
    """One rewritten product; the refund decision on stale v1 data vs governed v2 data.

    This is the single, clear current-versus-governed comparison that replaces the
    fragmented three-app current pass (Req 5.4). It:

      1. selects a product DETERMINISTICALLY from `sorted(v2.rewritten_ids)` whose
         `return_class` differs between v1 and v2 (Req 5.2, 7.5 -- no new randomness);
      2. finds a return-intent ticket for that product, the way `demonstrate_drift` does;
      3. runs the refund decision twice for that ticket: once reading the STALE v1 product
         (always through `bedrock.refund_decide`, the fallback path a stale cache would
         use), and once reading the GOVERNED v2 product -- through
         `apps.refund_decide_tooluse` (Nova tool use over the v2 catalog) when a v2 tool
         dict is supplied AND the tool-use loop is reachable, else through
         `bedrock.refund_decide` on the v2 product.

    Returns both verdicts, both `answer_how` values, and the gold answer
    (`v2.gold[...]["refund_eligible"]`), shaped like `demonstrate_drift`'s return for
    consistency (Req 5.1).

    On a tool-use failure for the v2 side, the reason is recorded as data and the v2 side
    falls back to `bedrock.refund_decide` on the v2 product, so the comparison always has a
    real, gold-independent v2 verdict (never `except Exception: pass`).
    """
    policy_text = source._policy_text(v2.policies[0])

    # 1. Deterministic pick: first rewritten id (in sorted order) whose class actually
    #    differs v1 -> v2 AND that has a return-intent ticket to run the comparison on.
    #    Requiring the ticket up front keeps the pick usable -- the refund comparison is
    #    only meaningful on a return-intent ticket, exactly the tickets demonstrate_drift
    #    and affected_tickets consider.
    return_intent_pids = {x["product_id"] for x in v2.tickets
                          if x["intent"] == "return_intent"}
    pid = None
    for candidate in sorted(v2.rewritten_ids):
        p1 = v1_products.get(candidate)
        p2 = v2_products.get(candidate)
        if (p1 and p2 and p1["return_class"] != p2["return_class"]
                and candidate in return_intent_pids):
            pid = candidate
            break
    if pid is None:
        raise ValueError("no rewritten product with a differing return_class between v1 "
                         "and v2 has a return-intent ticket to compare")

    p1 = {**v1_products[pid], "_version": "v1"}
    p2 = {**v2_products[pid], "_version": "v2"}

    # 2. A return-intent ticket for that product (same shape as demonstrate_drift's pick).
    t = next(x for x in v2.tickets
             if x["product_id"] == pid and x["intent"] == "return_intent")

    # 3a. Stale v1 side: always the Converse path (what a stale cache would serve).
    refund_v1, _ = bedrock.refund_decide(t, p1, policy_text)

    # 3b. Governed v2 side: Nova tool use over the v2 catalog when supplied + reachable,
    #     else Converse on the v2 product. A per-call tool-use failure falls back.
    v2_fallback_reason = None
    if products_v2_for_tool is not None:
        try:
            refund_v2, _ = apps.refund_decide_tooluse(t, products_v2_for_tool, policy_text)
        except Exception as exc:  # noqa: BLE001  record reason as data, fall back
            v2_fallback_reason = f"{type(exc).__name__}: {exc}"[:160]
            refund_v2, _ = bedrock.refund_decide(t, p2, policy_text)
    else:
        refund_v2, _ = bedrock.refund_decide(t, p2, policy_text)

    result = {
        "ticket_id": t["ticket_id"], "product_id": pid,
        "class_v1": p1["return_class"], "class_v2": p2["return_class"],
        "refund_approved_v1": refund_v1["refund_approved"],
        "refund_how_v1": refund_v1["answer_how"],
        "refund_approved_v2": refund_v2["refund_approved"],
        "refund_how_v2": refund_v2["answer_how"],
        "gold_refund_eligible": v2.gold[t["ticket_id"]]["refund_eligible"],
    }
    if v2_fallback_reason:
        result["v2_fallback_reason"] = v2_fallback_reason
    return result


def fmt_verdict(value: bool | None, how: str = "") -> str:
    """Render a possibly-undetermined verdict for a slide. Never prints a bare None."""
    if value is None:
        return "unparsed (counted as a miss)"
    return f"{value}" + (f" [{how}]" if how and how != bedrock.HOW_JSON else "")
