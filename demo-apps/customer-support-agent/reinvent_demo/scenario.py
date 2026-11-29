"""Scenario orchestration.

Phase 1 assembles the fragmented current state and records the baseline the Beat-5
scoreboard is built from. The shape of the fragmentation is the point:

  the source of truth moves v1 -> v2 (marketing rewrites DESCRIPTIONS_REWRITTEN
  product descriptions), but each consumer sits behind its OWN pipeline with its OWN
  refresh cadence, so they diverge:

      chat (RAG)          re-indexes frequently        -> already on v2 (fresh)
      triage (fine-tune)  retrained on a schedule      -> still on v1 (stale)
      refund (tool use)   product cache refreshes slow -> still on v1 (stale)

  Same product, two different answers -- and nobody notices until a customer does.

Phase 2 (added later) rebuilds this on one governed source with an evaluation gate.
"""

from __future__ import annotations

import json

from . import (config, consumers as C, costs, demo_capture, evidence as ev, governed,
               source)

# Freshness of each private copy in the fragmented world.
CURRENT_COPY_VERSION = {
    "chat": config.DATA_VERSION_AFTER,    # v2 -- RAG index refreshed
    "triage": config.DATA_VERSION_BEFORE,  # v1 -- model not retrained since the rewrite
    "refund": config.DATA_VERSION_BEFORE,  # v1 -- tool cache not refreshed
}

# Illustrative: with no evaluation gate, drift is found when customers escalate.
DRIFT_DETECTION_MINUTES_CURRENT = 3 * 24 * 60  # ~3 days to a pattern of complaints


def materialise(v1: source.Source, v2: source.Source) -> dict:
    """Write the source-of-truth versions and the three private copies to disk.

    The private copies make "three duplicated pipelines" tangible: three directories,
    each a full copy of the source at a different version.
    """
    versions = {config.DATA_VERSION_BEFORE: v1, config.DATA_VERSION_AFTER: v2}
    manifests = {"source_of_truth": {}, "copies": {}}
    for ver, src in versions.items():
        manifests["source_of_truth"][ver] = source.write(src, config.DATA_DIR / ver)
    for consumer, ver in CURRENT_COPY_VERSION.items():
        dest = config.COPIES_DIR / consumer
        manifests["copies"][consumer] = source.write(versions[ver], dest)
    (config.STATE_DIR / "materialise.json").write_text(json.dumps(manifests, indent=2, default=str))
    return manifests


def build_current_consumers(v1: source.Source, v2: source.Source) -> dict:
    """Instantiate the three consumers bound to their private copy versions."""
    by_ver = {config.DATA_VERSION_BEFORE: v1, config.DATA_VERSION_AFTER: v2}
    chat = C.ChatAssistant(by_ver[CURRENT_COPY_VERSION["chat"]])
    triage = C.TriageModel()
    triage.train(by_ver[CURRENT_COPY_VERSION["triage"]])
    refund = C.RefundAgent(by_ver[CURRENT_COPY_VERSION["refund"]])
    return {"chat": chat, "triage": triage, "refund": refund}


def cross_app_consistency(chat: C.ChatAssistant, refund: C.RefundAgent,
                          truth: source.Source, affected: set[str]) -> dict:
    """Do chat and the refund agent give the SAME refund-eligibility answer?

    Measured on the affected return tickets. In the fragmented world chat is on v2 and
    the refund agent on v1, so for a rewritten product they disagree -- the literal
    "same product, two different answers" beat.
    """
    n = agree = 0
    example = None
    for t in truth.tickets:
        if t["intent"] != "return_intent" or t["ticket_id"] not in affected:
            continue
        c_ans, _ = chat.answer_return_question(t["product_id"])
        r_ans, _ = refund.decide_refund(t)
        n += 1
        same = c_ans["refund_eligible"] == r_ans["refund_approved"]
        agree += same
        if example is None and not same:
            example = {
                "product_id": t["product_id"],
                "chat_says_eligible": c_ans["refund_eligible"],
                "chat_version": c_ans["source_version"],
                "refund_approves": r_ans["refund_approved"],
                "refund_version": r_ans["tool_snapshot_version"],
            }
    return {"n": n, "agreement_rate": round(agree / n, 4) if n else 0.0, "example": example}


def _daily_cost(per_call: C.Usage, workload: str) -> costs.DailyProjection:
    return costs.project_daily(workload, per_call, lever="none")


def record_current_state(v1: source.Source, v2: source.Source) -> dict:
    """Run the fragmented consumers against current truth (v2) and record baseline.

    Returns a results dict; all numbers are also written as evidence records.
    """
    truth = v2
    affected = set(source.affected_tickets(v2))
    cons = build_current_consumers(v1, v2)
    chat, triage, refund = cons["chat"], cons["triage"], cons["refund"]

    # --- run + score -------------------------------------------------------
    tri_score, tri_usage = C.score_triage(triage, truth, affected)
    ref_score, ref_usage = C.score_refunds(refund, truth)
    chat_res = C.score_chat(chat, truth, affected)
    consistency = cross_app_consistency(chat, refund, truth, affected)

    tri = tri_score.rates()
    ref = ref_score.rates()

    # --- findings (qualitative, phase=current) -----------------------------
    ev.finding("source_copies", "One source, three private copies — no shared version",
               ev.BAD, ev.CURRENT,
               detail=f"chat={CURRENT_COPY_VERSION['chat']}, triage={CURRENT_COPY_VERSION['triage']}, "
                      f"refund={CURRENT_COPY_VERSION['refund']}")
    ev.finding("freshness_coordination", "Freshness is coordinated across consumers",
               ev.BAD, ev.CURRENT, detail="each pipeline refreshes on its own cadence")
    ev.finding("drift_detection", "Drift is caught by an evaluation gate before rollout",
               ev.BAD, ev.CURRENT, detail="no gate; surfaces as customer escalations")
    ev.finding("answer_consistency", "Same product gets the same answer across apps",
               ev.BAD, ev.CURRENT,
               detail=f"chat vs refund agree on {consistency['agreement_rate']*100:.0f}% of affected tickets")

    # --- metrics (numeric, phase=current) ----------------------------------
    ev.metric("triage_affected_acc", "Triage accuracy on rewritten products", ev.CURRENT,
              tri["affected_queue_accuracy"] * 100, unit="%",
              detail=f"{tri['affected_n']} affected tickets")
    ev.metric("triage_overall_acc", "Triage queue accuracy (overall)", ev.CURRENT,
              tri["queue_accuracy"] * 100, unit="%")
    ev.metric("chat_affected_acc", "Chat accuracy on rewritten products", ev.CURRENT,
              chat_res["affected_accuracy"] * 100, unit="%")
    ev.metric("refund_accuracy", "Refund decision accuracy", ev.CURRENT,
              ref["accuracy"] * 100, unit="%")
    ev.metric("refund_wrongly_approved", "Refunds wrongly approved (policy now forbids)",
              ev.CURRENT, ref["wrongly_approved"], unit="count", lower_is_better=True)
    ev.metric("answer_consistency", "Cross-app answer consistency (affected)", ev.CURRENT,
              consistency["agreement_rate"] * 100, unit="%")
    ev.metric("drift_detection_time", "Time to detect drift", ev.CURRENT,
              DRIFT_DETECTION_MINUTES_CURRENT, unit="min", lower_is_better=True,
              detail="by customer escalation (illustrative)")
    ev.metric("source_copy_count", "Duplicated copies of the source", ev.CURRENT,
              len(CURRENT_COPY_VERSION), unit="copies", lower_is_better=True)

    # --- baseline cost (on-demand, no levers) ------------------------------
    per_call = {
        "chat": costs.representative_usage(chat_res["usage"], chat_res["n"]),
        "triage": costs.representative_usage(tri_usage, tri["n"]),
        "refund": costs.representative_usage(ref_usage, ref["n"]),
    }
    daily_rows = [_daily_cost(per_call[w], w).as_row() for w in ("chat", "triage", "refund")]
    daily_cost = sum(r["cost_per_day"] for r in daily_rows)
    daily_tokens = sum(r["tokens_per_day"] for r in daily_rows)
    ev.metric("daily_cost", "Serving cost per day", ev.CURRENT,
              daily_cost, unit="$", lower_is_better=True, detail="on-demand, no levers")
    ev.metric("daily_tokens", "Token volume per day", ev.CURRENT,
              daily_tokens, unit="tokens", lower_is_better=True)

    return {
        "truth_version": truth.version,
        "affected": len(affected),
        "triage": tri,
        "refund": ref,
        "chat": {k: v for k, v in chat_res.items() if k != "usage"},
        "consistency": consistency,
        "daily_rows": daily_rows,
        "daily_cost": round(daily_cost, 2),
        "daily_tokens": daily_tokens,
        "per_call": {w: vars(u) for w, u in per_call.items()},
    }


# ==========================================================================
# Phase 2 -- the governed single source
# ==========================================================================


def build_governed_product(v1: source.Source) -> governed.GovernedDataProduct:
    """Create the governed product on v1 and subscribe all three consumers."""
    dp = governed.GovernedDataProduct(config.DATA_PRODUCT_NAME, v1)
    dp.subscribe_all()
    return dp


def run_eval_gate(dp: governed.GovernedDataProduct, v2: source.Source) -> governed.GateOutcome:
    """Owner proposes v2; the gate scores every consumer against the new gold.

    The outcome is captured for Beat 3 as a side effect, the same way `aws_run.eval_gate`
    captures its own. Here the gate's promotion DOES remediate what it flagged, since
    `record_governed_state` calls `promote(remediate=True)` on consumers this function
    just scored, so `enforced` is True and the note says what remediation means.
    """
    outcome = dp.propose(v2)
    demo_capture.capture_gate(
        outcome, threshold=governed.EVAL_GATE_THRESHOLD, enforced=True,
        enforcement_note="Promotion remediates what this gate flagged: a flagged triage "
                         "model is retrained on the proposed version and a stale refund "
                         "tool cache is refreshed, both before the version advances.")
    return outcome


def record_governed_state(dp: governed.GovernedDataProduct, v2: source.Source,
                          gate: governed.GateOutcome) -> dict:
    """Promote v2 through remediation and record the governed-phase evidence.

    Cost here uses the levers (notebook 02 detail); the scoreboard's governed column is
    the post-lever, post-remediation world.
    """
    truth = v2
    affected = set(source.affected_tickets(v2))

    # promote with remediation (retrain flagged triage, refresh refund, re-index chat)
    dp.promote(v2.version, remediate=True)
    scored = dp.score(truth)
    tri, ref, chat = scored["triage"], scored["refund"], scored["chat"]

    # cross-app consistency now that everyone reads the same version
    consistency = cross_app_consistency(dp.chat, dp.refund, truth, affected)

    # --- findings (governed) ----------------------------------------------
    ev.finding("source_copies", "One governed source, three subscribers — one version",
               ev.GOOD, ev.GOVERNED, detail=f"all consumers on {dp.version}")
    ev.finding("freshness_coordination", "Freshness is coordinated across consumers",
               ev.GOOD, ev.GOVERNED, detail="one promotion updates every consumer")
    ev.finding("drift_detection", "Drift is caught by an evaluation gate before rollout",
               ev.GOOD, ev.GOVERNED,
               detail=f"gate flagged {gate.flagged or ['none']} before promotion")
    ev.finding("answer_consistency", "Same product gets the same answer across apps",
               ev.GOOD, ev.GOVERNED,
               detail=f"chat vs refund agree on {consistency['agreement_rate']*100:.0f}% of affected tickets")

    # --- metrics (governed) -----------------------------------------------
    ev.metric("triage_affected_acc", "Triage accuracy on rewritten products", ev.GOVERNED,
              tri["affected_queue_accuracy"] * 100, unit="%",
              detail=f"{tri['affected_n']} affected tickets, retrained on {dp.version}")
    ev.metric("triage_overall_acc", "Triage queue accuracy (overall)", ev.GOVERNED,
              tri["queue_accuracy"] * 100, unit="%")
    ev.metric("chat_affected_acc", "Chat accuracy on rewritten products", ev.GOVERNED,
              chat["affected_accuracy"] * 100, unit="%")
    ev.metric("refund_accuracy", "Refund decision accuracy", ev.GOVERNED,
              ref["accuracy"] * 100, unit="%")
    ev.metric("refund_wrongly_approved", "Refunds wrongly approved (policy now forbids)",
              ev.GOVERNED, ref["wrongly_approved"], unit="count", lower_is_better=True)
    ev.metric("answer_consistency", "Cross-app answer consistency (affected)", ev.GOVERNED,
              consistency["agreement_rate"] * 100, unit="%")
    ev.metric("drift_detection_time", "Time to detect drift", ev.GOVERNED,
              governed.DRIFT_DETECTION_MINUTES_GOVERNED, unit="min", lower_is_better=True,
              detail="one evaluation pass over the eval set (illustrative)")
    ev.metric("source_copy_count", "Duplicated copies of the source", ev.GOVERNED,
              1, unit="copies", lower_is_better=True)

    return {
        "version": dp.version,
        "gate": {"flagged": gate.flagged,
                 "results": [vars(r) for r in gate.results]},
        "triage": tri,
        "refund": ref,
        "chat": chat,
        "consistency": consistency,
        "usage": {
            "chat": scored["chat_usage"],
            "triage": scored["triage_usage"],
            "refund": scored["refund_usage"],
            "n": {"chat": chat["n"], "triage": tri["n"], "refund": ref["n"]},
        },
    }


# ==========================================================================
# Cost levers (notebook 02) -- applied to the governed serving paths
# ==========================================================================

# Which lever attaches to which workload, and why. Straight from §4:
#   chat    prompt caching  -- a stable governed system prefix, reused every call
#   triage  batch           -- latency-tolerant, runs overnight on versioned inputs
#   refund  distillation    -- high-volume look-alike decisions, gated by the eval set
LEVER_PLAN = {
    "chat": ("cache", "stable governed system prefix -> high cache hit ratio"),
    "triage": ("batch", "overnight batch over versioned inputs"),
    "refund": ("distill", "high-volume look-alike decisions, eval-gated student model"),
}

CACHE_HIT_RATIO = 0.90


def compute_governed_usage(dp: governed.GovernedDataProduct, v2: source.Source) -> dict:
    """Promote (if needed) and return the per-workload usage dict record_cost_levers wants.

    Lets the cost-lever notebook obtain usage without re-recording correctness metrics.
    """
    if dp.version != v2.version:
        dp.promote(v2.version, remediate=True)
    scored = dp.score(v2)
    return {
        "chat": scored["chat_usage"],
        "triage": scored["triage_usage"],
        "refund": scored["refund_usage"],
        "n": {"chat": scored["chat"]["n"], "triage": scored["triage"]["n"],
              "refund": scored["refund"]["n"]},
    }


def record_cost_levers(governed_usage: dict) -> dict:
    """Project daily cost with no levers vs with levers, per workload, and record it.

    `governed_usage` is the dict returned by record_governed_state()['usage'].
    """
    per_call = {
        w: costs.representative_usage(governed_usage[w], governed_usage["n"][w])
        for w in ("chat", "triage", "refund")
    }

    baseline_rows, lever_rows = [], []
    for w in ("chat", "triage", "refund"):
        base = costs.project_daily(w, per_call[w], lever="none")
        lever, _why = LEVER_PLAN[w]
        applied = costs.project_daily(w, per_call[w], lever=lever,
                                      cache_hit_ratio=CACHE_HIT_RATIO if lever == "cache" else 0.0)
        baseline_rows.append(base.as_row())
        lever_rows.append({**applied.as_row(), "why": LEVER_PLAN[w][1]})

    base_cost = sum(r["cost_per_day"] for r in baseline_rows)
    lever_cost = sum(r["cost_per_day"] for r in lever_rows)
    lever_tokens = sum(r["tokens_per_day"] for r in lever_rows)

    ev.metric("daily_cost", "Serving cost per day", ev.GOVERNED,
              lever_cost, unit="$", lower_is_better=True,
              detail=f"caching+batch+distillation vs ${base_cost:,.2f} on-demand")
    ev.metric("daily_tokens", "Token volume per day", ev.GOVERNED,
              lever_tokens, unit="tokens", lower_is_better=True)
    ev.metric("cache_hit_ratio", "Prompt cache hit ratio (chat)", ev.GOVERNED,
              CACHE_HIT_RATIO * 100, unit="%")

    return {
        "baseline_rows": baseline_rows,
        "lever_rows": lever_rows,
        "baseline_cost": round(base_cost, 2),
        "lever_cost": round(lever_cost, 2),
        "savings_pct": round((base_cost - lever_cost) / base_cost * 100, 1) if base_cost else 0.0,
    }
