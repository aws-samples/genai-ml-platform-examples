"""Demo-moment artifacts for the AIM363 chalk talk.

The scoreboard (`evidence.py`) answers "what were the numbers". This module answers
"show me the one thing that happened" for the per-slide demo beats, as a replayable
record on disk:

    Slide 1   Divergence  one product, two apps, their two answers and the versions read
    Slide 3   Gate        every consumer scored against the proposed version, pre-promotion
    Slide 15  Catalog     the managed-KB answer AND the governed source it cited
    Slide 16  Triage      the route, and the product snapshot it was routed from
    Slide 17  Refunds     the tool-call log: product_lookup -> the v2 return class

All are written as JSON under `config.ARTIFACT_DIR / "demo"`, one file per captured
moment, exactly the way `evidence.metric()` writes one file per measurement. They are a
SIDE EFFECT: the capturing functions keep their existing return shapes and dict keys
unchanged, so the cost model, the scoreboard, and every property test are untouched.

Honesty rules (same as the rest of the demo):
  * Nothing here is fabricated. A citation records the source URI the retrieve API
    actually returned; a tool-call log records the toolUse/toolResult turns that
    actually happened. If a field is absent, it is recorded as absent, not invented.
  * No `except Exception: pass`. Capture is best-effort for the DISPLAY only -- it must
    never change a graded answer or mask a real failure -- so a capture error is
    recorded as data in the artifact's own `capture_error` field and the caller
    proceeds. The answer the slide grades is produced by the app code, not here.
"""

from __future__ import annotations

import datetime as _dt
import json
import pathlib
from dataclasses import asdict, dataclass, field
from typing import Any

from . import config

DEMO_DIR = config.ARTIFACT_DIR / "demo"
DEMO_DIR.mkdir(parents=True, exist_ok=True)


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat()


def _safe(name: str) -> str:
    return "".join(c if c.isalnum() or c in "-_." else "_" for c in name)


def _write(moment: str, key: str, payload: dict) -> pathlib.Path:
    path = DEMO_DIR / f"{_safe(moment)}.{_safe(key)}.json"
    path.write_text(json.dumps(payload, indent=2, default=str))
    return path


# --------------------------------------------------------------------------
# Slide 15 -- Catalog: answer grounded in the governed product
# --------------------------------------------------------------------------


@dataclass
class Citation:
    """One retrieved passage's provenance, read from a `retrieve` result entry.

    `source_uri` is the S3 location the managed KB returned (it carries the governed
    version prefix, e.g. `.../v2/...`); `is_governed_version` records whether that marker
    is present rather than asserting it. `score` is the KB's relevance score when present.
    """

    source_uri: str = ""
    score: float | None = None
    is_governed_version: bool = False
    snippet: str = ""


def score_fmt(score: Any) -> str:
    """A retrieval score as a short string, or "" when there is none.

    Formatted here rather than in the console, which renders strings and does no
    arithmetic. A raw score reached a projector once as `0.8657054901123047`, sixteen
    digits of a number nobody in the room needed past the second one.

    `demo_feed` calls this to backfill records captured before the field existed, so
    this stays the only place the format is written down.
    """
    if isinstance(score, bool) or not isinstance(score, (int, float)):
        return ""
    return f"{score:.2f}"


def _location_uri(result: dict) -> str:
    """Pull the source URI out of a `retrieve` result's `location`, across its shapes.

    The managed KB reports provenance under `location`, whose inner key depends on the
    connector (`s3Location.uri`, `webLocation.url`, ...). Return the first URI found, or
    "" if none -- never guessed.
    """
    loc = result.get("location") or {}
    for inner in loc.values():
        if isinstance(inner, dict):
            uri = inner.get("uri") or inner.get("url")
            if uri:
                return str(uri)
    return ""


def citations_from_retrieve(resp: dict, *, version_marker: str = "/v2/") -> list[Citation]:
    """Build Citation rows from a raw `bedrock-agent-runtime.retrieve` response.

    Reads `retrievalResults[].location` for the source URI and `.score` for relevance,
    and flags whether the URI carries `version_marker` (the governed-version proof the
    Catalog slide makes). Passages with no location still yield a row (empty URI) so the
    count matches what retrieve returned.
    """
    rows: list[Citation] = []
    for result in resp.get("retrievalResults", []) or []:
        uri = _location_uri(result)
        text = (result.get("content") or {}).get("text") or ""
        rows.append(Citation(
            source_uri=uri,
            score=result.get("score"),
            is_governed_version=version_marker in uri,
            snippet=text.strip().replace("\n", " ")[:160],
        ))
    return rows


def capture_catalog_citation(product_id: str, question: str, answer: dict,
                             citations: list[Citation], *,
                             capture_error: str = "") -> pathlib.Path:
    """Write the Catalog demo artifact: the answer plus the governed sources it cited.

    `answer` is the dict `chat_answer_kb` already returns (passed through unchanged).
    `cited_governed` is True when at least one citation carries the governed-version
    marker -- the on-slide claim "answer grounded in the governed product".
    """
    payload = {
        "moment": "catalog",
        "slide": 15,
        "ts": _now(),
        "mode": config.MODE,
        "product_id": product_id,
        "question": question,
        "answer": answer,
        "citations": [{**asdict(c), "score_fmt": score_fmt(c.score)} for c in citations],
        "cited_governed": any(c.is_governed_version for c in citations),
        "citation_count": len(citations),
        "capture_error": capture_error,
    }
    return _write("catalog", product_id or "unknown", payload)


# --------------------------------------------------------------------------
# Beat 1 -- one product, two apps, two answers
# --------------------------------------------------------------------------


@dataclass
class AppAnswer:
    """One app's answer about one product, and the source version it read.

    `verdict` is the app's own boolean (refund eligible / refund approved) or None when it
    could not be read. `source_version` is the version of the product data THAT APP was
    looking at, which is the whole explanation for a disagreement.
    """

    app: str                  # "chat" | "refund" | "triage"
    reads: str                # human text: what this app reads, e.g. "RAG index"
    source_version: str       # "v1" | "v2"
    verdict: bool | None
    detail: str = ""          # the app's own message / reason, verbatim


def capture_divergence(product_id: str, ticket: dict, left: AppAnswer, right: AppAnswer,
                       *, capture_error: str = "") -> pathlib.Path:
    """Write the Beat-1 artifact: two apps, one product, their two answers.

    Notebook 00 already demonstrated this in print -- chat on the v2 index against the
    refund agent's v1 cache -- but recorded nothing, so the console had no way to render
    the beat. The AWS run cannot supply it either: its current-state pass routes through
    the Converse fallback, so every captured route came from the governed pass and no
    ticket had two snapshots to compare.

    `agree` is computed from the two verdicts rather than asserted, and a verdict that
    could not be read makes it None: two unreadable answers are not agreement, and an
    unreadable one is not a disagreement either.
    """
    agree: bool | None
    if left.verdict is None or right.verdict is None:
        agree = None
    else:
        agree = left.verdict == right.verdict
    payload = {
        "moment": "divergence",
        "slide": 1,
        "ts": _now(),
        "mode": config.MODE,
        "product_id": product_id,
        "ticket": _ticket_view(ticket),
        "left": asdict(left),
        "right": asdict(right),
        "agree": agree,
        "versions_differ": left.source_version != right.source_version,
        "capture_error": capture_error,
    }
    return _write("divergence", product_id or "unknown", payload)


# --------------------------------------------------------------------------
# Beat 3 -- the evaluation gate: every consumer, scored before promotion
# --------------------------------------------------------------------------


def capture_gate(outcome: Any, *, threshold: float, enforced: bool = False,
                 enforcement_note: str = "", held: bool = False,
                 approved: bool = False, approved_by: str = "",
                 actions: list[dict] | None = None,
                 capture_error: str = "") -> pathlib.Path:
    """Write the Beat-3 artifact: the gate's per-consumer verdict on a proposed version.

    `outcome` is a `governed.GateOutcome` from either mode: `governed.propose()` locally
    or `aws_run.eval_gate()` on the AWS run's measured scores. Both carry the same
    `EvalResult` list, so one capture serves both and the console does not need to know
    which produced it.

    `enforced` is the field that keeps this beat honest, and it defaults to False. A gate
    that evaluates and a gate that blocks are different claims. `enforcement_note` says
    what the reader should conclude, and the console renders it next to the verdict
    rather than under a disclosure triangle.

    `held` and `approved` separate the two halves of a blocking gate: the rollout was
    withheld, and then somebody released it. A record with `held=True, approved=False` is
    a run that stopped at the gate and is the correct artifact for that run, not a broken
    one. `actions` is what the release actually did, per consumer, derived by
    `aws_run.remediate` from the version tags rather than asserted, so a consumer that
    was already current appears as a no-op instead of as a fix.

    Each result is copied verbatim, including the metric it was judged on. Beat 3 used to
    point an audience at an evaluation job that does not exist in AWS mode; this is the
    artifact it should have been showing.
    """
    results = []
    for r in getattr(outcome, "results", []) or []:
        score = getattr(r, "score", None)
        results.append({
            "consumer": getattr(r, "consumer", ""),
            "metric": getattr(r, "metric", ""),
            "score": score,
            # Formatted here, like `evidence.Metric.fmt`, because the console renders
            # strings and does no arithmetic. A raw 0.962 reached the screen as sixteen
            # digits the one time a float was handed over unformatted.
            "score_fmt": f"{score*100:.1f}%" if isinstance(score, (int, float)) else "",
            "passed": bool(getattr(r, "passed", False)),
            "detail": str(getattr(r, "detail", "") or ""),
        })
    flagged = list(getattr(outcome, "flagged", []) or [])
    version = str(getattr(outcome, "proposed_version", "") or "")
    payload = {
        "moment": "gate",
        "slide": 3,
        "ts": _now(),
        "mode": config.MODE,
        "proposed_version": version,
        "threshold": threshold,
        "threshold_fmt": f"{threshold:.0%}" if isinstance(threshold, (int, float)) else "",
        "results": results,
        "flagged": flagged,
        # Derived from the results, not asserted: a gate with nothing flagged is a clean
        # gate, and saying so is how a run where the drift did NOT reproduce reads
        # correctly instead of looking broken.
        "decision": "flagged" if flagged else "clean",
        "enforced": bool(enforced),
        "enforcement_note": enforcement_note,
        "held": bool(held),
        "approved": bool(approved),
        "approved_by": approved_by,
        "actions": list(actions or []),
        # Derived, so the headline cannot disagree with the list under it: a consumer is
        # only counted as remediated if its own action says the version it read changed.
        "remediated": [a.get("consumer", "") for a in (actions or [])
                       if a.get("remediated")],
        "capture_error": capture_error,
    }
    return _write("gate", version or "unknown", payload)


# --------------------------------------------------------------------------
# Slide 16 -- Triage: the route, and the snapshot it was routed from
# --------------------------------------------------------------------------


@dataclass
class IndexedProduct:
    """The product record the triage app read, as the model was shown it.

    Beat 1 puts chat and triage on screen together for ONE product and shows two
    different answers. What differs is the snapshot each app read, so that snapshot is
    what has to be on record. `return_class` is the routing-relevant payload and
    `description` is the prose that states it -- the model routes from the prose, so both
    are kept and neither is summarised.

    `present=False` means the snapshot held no row for the ticket's product_id. That is
    recorded as absence, not as a default class: an input the app could not read is not a
    returnable item.
    """

    product_id: str = ""
    return_class: str = ""
    season: str = ""
    description: str = ""
    present: bool = True


def indexed_product_from(product: dict | None) -> IndexedProduct:
    """Read an `IndexedProduct` off the snapshot dict the triage app was handed.

    The description limit is generous on purpose: the class sentence sits at the END of
    the generated description (`source._describe`), so a tight truncation would cut away
    the one sentence the slide is about.
    """
    if not product:
        return IndexedProduct(present=False)
    return IndexedProduct(
        product_id=str(product.get("product_id", "") or ""),
        return_class=str(product.get("return_class", "") or ""),
        season=str(product.get("season", "") or ""),
        description=str(product.get("description", "") or "")[:400],
    )


# The ticket fields worth showing next to a route. An allow-list rather than the whole
# ticket dict: gold lives in `Source.gold`, keyed separately, and it must stay impossible
# for a field added to a ticket later to reach a display artifact and let the UI render
# the right answer beside the model's answer.
_TICKET_FIELDS = ("ticket_id", "channel", "intent", "product_name",
                  "customer_tier", "repeat_contact_count", "weeks_since_order")


def _ticket_view(ticket: dict | None) -> dict:
    """The shown subset of a ticket, plus its transcript."""
    t = ticket or {}
    view = {k: t.get(k) for k in _TICKET_FIELDS if k in t}
    view["transcript"] = str(t.get("transcript", "") or "")[:400]
    return view


def _triage_key(ticket_id: str, indexed: IndexedProduct) -> str:
    """One file per (ticket, snapshot class), so the two Beat-1 panes cannot collide.

    A full run routes the same ticket twice -- once from the stale private copy, once
    from the governed product -- and for a rewritten product those snapshots state
    DIFFERENT return classes. Keying on the class read from the snapshot, rather than on
    a phase label the caller passes in, keeps the filename derived from what the model
    actually saw.

    When the two snapshots agree there was no divergence to show, and the second record
    replacing the first loses nothing.
    """
    base = _safe(ticket_id or "unknown")
    return f"{base}.{indexed.return_class}" if indexed.return_class else base


def capture_triage_route(ticket: dict, indexed: IndexedProduct, decision: dict | None,
                         *, raw_text: str = "", parse_reason: str = "",
                         endpoint_name: str = "", capture_error: str = "") -> pathlib.Path:
    """Write the Triage demo artifact: one ticket, the snapshot read, the route returned.

    `decision` is the parsed triage contract (`queue`, `priority`, `policy_citation`) when
    the model's answer satisfied it, and None when it did not -- in which case
    `parse_reason` carries the reason as data and `raw_text` carries what the model
    actually said. An unreadable answer is recorded as unreadable; no queue is inferred
    here, because inferring one is grading and grading belongs to `aws_run._grade_queue`.
    """
    payload = {
        "moment": "triage",
        "slide": 16,
        "ts": _now(),
        "mode": config.MODE,
        "ticket_id": str((ticket or {}).get("ticket_id", "") or ""),
        "product_id": str((ticket or {}).get("product_id", "") or ""),
        "ticket": _ticket_view(ticket),
        "indexed": asdict(indexed),
        "decision": decision or {},
        "decided": decision is not None,
        "parse_reason": parse_reason,
        "raw_text": str(raw_text or "")[:600],
        "endpoint_name": endpoint_name,
        "capture_error": capture_error,
    }
    return _write("triage", _triage_key(payload["ticket_id"], indexed), payload)


# --------------------------------------------------------------------------
# Slide 17 -- Refunds: the tool-call log
# --------------------------------------------------------------------------


@dataclass
class ToolCall:
    """One toolUse/toolResult exchange from a Converse tool-use loop."""

    name: str
    tool_use_id: str = ""
    input: dict[str, Any] = field(default_factory=dict)
    output: dict[str, Any] = field(default_factory=dict)


def capture_refund_tool_log(ticket_id: str, product_id: str, decision: dict,
                            tool_calls: list[ToolCall], *,
                            capture_error: str = "") -> pathlib.Path:
    """Write the Refunds demo artifact: the tool-call log behind one refund decision.

    `decision` is the dict `refund_decide_tooluse` already returns (unchanged). The log
    shows each `product_lookup` call and the `return_class` the governed tool returned --
    the "the tool returns the current policy" beat. `returned_class` surfaces the class
    from the first product_lookup result for a one-glance slide read.
    """
    returned_class = ""
    for call in tool_calls:
        if call.name == "product_lookup":
            returned_class = str(call.output.get("return_class", "") or "")
            if returned_class:
                break
    payload = {
        "moment": "refund",
        "slide": 17,
        "ts": _now(),
        "mode": config.MODE,
        "ticket_id": ticket_id,
        "product_id": product_id,
        "decision": decision,
        "tool_calls": [asdict(c) for c in tool_calls],
        "returned_class": returned_class,
        "tool_call_count": len(tool_calls),
        "capture_error": capture_error,
    }
    return _write("refund", ticket_id or "unknown", payload)


# --------------------------------------------------------------------------
# Slide 18 -- Orchestration: one request, the right app
# --------------------------------------------------------------------------


@dataclass
class TraceRef:
    """A reference to the trace behind one routed request.

    Local path: `synthetic=True`, a trace-shaped record (the spans the supervisor would
    have emitted: route decision -> tool call -> tool result), clearly labelled as a
    rehearsal so no viewer mistakes it for a real X-Ray trace.
    Real path: `synthetic=False`, carrying the AgentCore `agent_runtime_arn` +
    `runtime_session_id` and the X-Ray `xray_trace_id` (read straight from the invoke
    response), so the slide links to the genuine trace; `spans` is empty in aws mode
    because the full spans live in CloudWatch GenAI Observability.
    """

    mode: str                       # "local" | "aws"
    synthetic: bool
    agent_runtime_arn: str = ""
    runtime_session_id: str = ""
    xray_trace_id: str = ""
    spans: list[dict] = field(default_factory=list)


def capture_orchestration(request_id: str, request: dict, route: str, tool_name: str,
                          tool_result: dict, trace: TraceRef, *,
                          reason: str = "", capture_error: str = "") -> pathlib.Path:
    """Write the slide-18 artifact: the request, the routing decision, the tool invoked,
    its result, and the trace reference.

    DISPLAY only, mirroring `capture_catalog_citation` / `capture_refund_tool_log`: it
    carries a `capture_error` field, never swallows an error (no `except Exception: pass`),
    and never alters a graded answer. `route` is one of catalog|triage|refund|cannot_route;
    `tool_result` is the wrapped capability's dict, passed through unchanged; `reason`
    explains a `cannot_route` as data. `trace` is serialized via `dataclasses.asdict`.
    """
    payload = {
        "moment": "orchestration",
        "slide": 18,
        "ts": _now(),
        "mode": config.MODE,
        "request_id": request_id,
        "request": request,
        "route": route,
        "tool_name": tool_name,
        "tool_result": tool_result,
        "trace": asdict(trace),
        "reason": reason,
        "capture_error": capture_error,
    }
    return _write("orchestration", request_id or "unknown", payload)
