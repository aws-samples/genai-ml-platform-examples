"""The three consuming applications, each bound to a data snapshot.

These are RULE-BASED STAND-INS, not real models. They are deterministic and need no
GPU or API, so the whole story runs in Kiro. Each one is faithful to its serving
pattern in the one way that matters for the demo: HOW IT KNOWS a product's return
class, and therefore whether it tracks a marketing rewrite or goes stale.

    ChatAssistant (RAG)     reads a LIVE description index. Answers reflect whatever
                            version the index currently points at. Refresh the index
                            and it tracks the change immediately.

    TriageModel (fine-tune) FROZEN at training time. It memorised each product's class
                            from the snapshot it trained on; that knowledge does not
                            move until the model is retrained. This is the stand-in for
                            "embeddings of the old description text".

    RefundAgent (tool use)  calls a product-lookup tool over ITS cached snapshot and a
                            policy tool. Correct iff the snapshot its tool reads is
                            fresh. In the fragmented world each team wired its own copy.

The output contract for triage is strict JSON, mirroring the interop demo's harness so
the same evaluation code applies:

    {"queue": <QUEUE>, "priority": <P1..P4>, "policy_citation": "<POLICY_ID#SEC>"}

A rough token estimate accompanies each call so the cost levers in Phase 2 have real
numbers to act on. Tokens are len(text)//4, the usual ballpark; overridable is not
needed because only RELATIVE cost across levers matters.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from . import config, source

# --------------------------------------------------------------------------
# Token accounting
# --------------------------------------------------------------------------


def est_tokens(text: str) -> int:
    return max(1, len(text) // 4)


@dataclass
class Usage:
    """Per-call token counts, split so prompt caching can be modelled later."""
    system_tokens: int = 0     # stable prefix (cacheable)
    context_tokens: int = 0    # retrieved/product context (fresh each call)
    input_tokens: int = 0      # the ticket / question
    output_tokens: int = 0
    # How many billed model calls produced the counts above. One for everything that
    # makes a single call, which is every local consumer and every plain Converse path,
    # so this changes no existing number. A Bedrock tool-use loop bills every turn, and
    # without this a cost row could not say what it was charging for.
    turns: int = 1

    def add(self, other: "Usage") -> None:
        self.system_tokens += other.system_tokens
        self.context_tokens += other.context_tokens
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.turns += other.turns

    def total_input(self) -> int:
        return self.system_tokens + self.context_tokens + self.input_tokens


# --------------------------------------------------------------------------
# Shared prompt scaffolding (the stable, cacheable system prefix)
# --------------------------------------------------------------------------

TRIAGE_SYSTEM = (
    "You are AnyCompany's support triage service. Read the ticket and the customer "
    "context and return a triage decision as a single JSON object and nothing else. "
    "No prose, no code fence.\n"
    'Schema: {"queue": <one of ' + "|".join(config.QUEUES) + '>, '
    '"priority": <one of ' + "|".join(config.PRIORITIES) + '>, '
    '"policy_citation": <POLICY_ID#SECTION>}\n'
    "Routing rules: a return/refund request routes by the product's current return "
    "class -- standard_30d -> returns_specialist, final_sale -> general_inquiry, "
    "hazmat_no_ship -> shipping_claims, warranty_only -> tech_support_tier1. Billing, "
    "technical, shipping and general questions route by their own content."
)

CHAT_SYSTEM = (
    "You are AnyCompany's customer chat assistant. Answer the customer's question "
    "about a product's return eligibility using ONLY the retrieved product description "
    "and return policy. Be concise and cite the policy id."
)

_RETURN_KEYWORDS = ["return", "refund", "money back", "send back", "send it back"]
_INTENT_KEYWORDS = {
    "billing": ["charged twice", "duplicate", "billed", "charge", "statement"],
    "tech": ["pair", "crashes", "reset", "connect", "app"],
    "shipping": ["tracking", "delivered", "soaked", "carton", "arrive"],
    "inquiry": ["back in stock", "colours", "colors", "planning ahead", "warranty if"],
}


def _keyword_intent(transcript: str) -> str:
    t = transcript.lower()
    if any(k in t for k in _RETURN_KEYWORDS):
        return "return_intent"
    best, score = "inquiry", 0
    for intent, kws in _INTENT_KEYWORDS.items():
        s = sum(1 for k in kws if k in t)
        if s > score:
            best, score = intent, s
    return best


def _priority(tier: str, repeat: int, queue: str, weeks: int) -> str:
    # Mirror source._priority so a correctly-classed prediction also gets priority right.
    if queue == "general_inquiry":
        return "P4"
    sla_breach = weeks >= 6 or repeat >= 3
    if tier == "platinum" and sla_breach:
        return "P1"
    if repeat >= 2 or sla_breach or tier == "gold":
        return "P2"
    return "P3"


def _citation(queue: str, policies: list[dict], ticket_id: str) -> str:
    family = source.POLICY_FAMILY[queue][1]
    return source._policy_for(family, policies, ticket_id)


# --------------------------------------------------------------------------
# 1. Chat assistant (RAG) -- reads a live index
# --------------------------------------------------------------------------


class ChatAssistant:
    """RAG over a description + policy index. Tracks whatever version it indexes."""

    pattern = "RAG"

    def __init__(self, index: source.Source):
        self.index_version = index.version
        self._desc = {p["product_id"]: p for p in index.products}
        self._policies = index.policies
        self._system_tokens = est_tokens(CHAT_SYSTEM)

    def refresh(self, index: source.Source) -> None:
        """Re-index against a new version. This is the cheap, frequent operation."""
        self.index_version = index.version
        self._desc = {p["product_id"]: p for p in index.products}
        self._policies = index.policies

    def answer_return_question(self, product_id: str) -> tuple[dict, Usage]:
        """Answer 'can I return this?' from the CURRENT indexed description."""
        p = self._desc[product_id]
        cls = p["return_class"]
        eligible = cls == config.REFUNDABLE_CLASS
        answer = {
            "product_id": product_id,
            "return_class": cls,
            "refund_eligible": eligible,
            "message": source.CLASS_SENTENCE[cls],
            "source_version": self.index_version,
        }
        # retrieved context = the product description + a policy snippet
        ctx = p["description"] + " " + source.CLASS_SENTENCE[cls]
        usage = Usage(
            system_tokens=self._system_tokens,
            context_tokens=est_tokens(ctx),
            input_tokens=est_tokens("can I return this product?"),
            output_tokens=est_tokens(answer["message"]),
        )
        return answer, usage


# --------------------------------------------------------------------------
# 2. Triage model (fine-tune) -- frozen at training time
# --------------------------------------------------------------------------


class TriageModel:
    """Fine-tune stand-in. Memorises product classes from its training snapshot.

    The frozen class map IS the model's stale knowledge. Retraining = rebuilding it
    from a newer snapshot. Everything else (keyword intent, priority rules) is stable
    logic the model also learned; only the product-class knowledge goes stale.
    """

    pattern = "fine-tune"

    def __init__(self):
        self.trained_version: str | None = None
        self._frozen_class: dict[str, str] = {}
        self._policies: list[dict] = []
        self._system_tokens = est_tokens(TRIAGE_SYSTEM)

    def train(self, snapshot: source.Source) -> dict:
        """Freeze product classes + policy set from this snapshot."""
        self.trained_version = snapshot.version
        self._frozen_class = {p["product_id"]: p["return_class"] for p in snapshot.products}
        self._policies = snapshot.policies
        return {
            "trained_on": snapshot.version,
            "products_memorised": len(self._frozen_class),
            "note": "rule-based fine-tune stand-in; not a trained network",
        }

    def predict(self, ticket: dict) -> tuple[str, Usage]:
        """Return strict-JSON triage for a ticket, using FROZEN product knowledge."""
        intent = _keyword_intent(ticket["transcript"])
        if intent == "return_intent":
            cls = self._frozen_class.get(ticket["product_id"], "standard_30d")
            queue = source.RETURN_INTENT_ROUTING[cls][0]
        else:
            queue = source.STABLE_INTENT_QUEUE[intent]
        priority = _priority(ticket["customer_tier"], ticket["repeat_contact_count"],
                             queue, ticket["weeks_since_order"])
        citation = _citation(queue, self._policies, ticket["ticket_id"])
        out = json.dumps({"queue": queue, "priority": priority, "policy_citation": citation},
                         separators=(",", ":"))
        usage = Usage(
            system_tokens=self._system_tokens,
            context_tokens=0,  # a fine-tune carries its knowledge in weights, not context
            input_tokens=est_tokens(ticket["transcript"]) + 12,
            output_tokens=est_tokens(out),
        )
        return out, usage


# --------------------------------------------------------------------------
# 3. Refund agent (tool use) -- reads its own cached snapshot via a tool
# --------------------------------------------------------------------------


class RefundAgent:
    """Tool-using agent. A product-lookup tool reads ITS cached snapshot.

    In the fragmented world the agent's product tool points at a private copy that
    refreshes on its own cadence, so its decision is correct only if that copy is
    current. This is where a stale read is DANGEROUS: it keeps approving refunds a new
    final-sale policy forbids.
    """

    pattern = "tool use"

    def __init__(self, product_snapshot: source.Source):
        self.snapshot_version = product_snapshot.version
        self._tool_desc = {p["product_id"]: p for p in product_snapshot.products}
        self._system_tokens = est_tokens("You are AnyCompany's refund agent. Use tools to decide.")

    def set_tool_snapshot(self, product_snapshot: source.Source) -> None:
        self.snapshot_version = product_snapshot.version
        self._tool_desc = {p["product_id"]: p for p in product_snapshot.products}

    def _lookup_product_tool(self, product_id: str) -> dict:
        p = self._tool_desc[product_id]
        return {"product_id": product_id, "return_class": p["return_class"]}

    def decide_refund(self, ticket: dict) -> tuple[dict, Usage]:
        """Approve/deny a refund for a return-intent ticket, via the product tool."""
        tool_result = self._lookup_product_tool(ticket["product_id"])
        cls = tool_result["return_class"]
        approve = cls == config.REFUNDABLE_CLASS
        decision = {
            "ticket_id": ticket["ticket_id"],
            "product_id": ticket["product_id"],
            "refund_approved": approve,
            "reason": ("within 30-day window" if approve
                       else f"blocked by return class {cls}: {source.CLASS_SENTENCE[cls]}"),
            "tool_snapshot_version": self.snapshot_version,
        }
        # tool-use spends tokens on the tool call + observation round trip
        tool_io = json.dumps(tool_result)
        usage = Usage(
            system_tokens=self._system_tokens,
            context_tokens=est_tokens(tool_io) + est_tokens(source.CLASS_SENTENCE[cls]),
            input_tokens=est_tokens(ticket["transcript"]) + 20,
            output_tokens=est_tokens(decision["reason"]),
        )
        return decision, usage


# --------------------------------------------------------------------------
# Evaluation -- reuse the interop contract (strict JSON), score against v2 truth
# --------------------------------------------------------------------------


def parse_strict(text: str) -> tuple[bool, dict | None, str]:
    raw = text.strip()
    if not (raw.startswith("{") and raw.endswith("}")):
        return False, None, "not a bare JSON object"
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError as e:
        return False, None, f"unparseable: {e}"
    if set(obj) != {"queue", "priority", "policy_citation"}:
        return False, obj, f"key set mismatch: {sorted(obj)}"
    if obj["queue"] not in config.QUEUES:
        return False, obj, f"queue out of vocabulary: {obj['queue']}"
    if obj["priority"] not in config.PRIORITIES:
        return False, obj, f"priority out of vocabulary: {obj['priority']}"
    if not re.fullmatch(r"[A-Z]{2}-\d{4}-\d{2}#\d\.\d", str(obj["policy_citation"])):
        return False, obj, f"citation malformed: {obj['policy_citation']}"
    return True, obj, ""


@dataclass
class TriageScore:
    n: int = 0
    json_valid: int = 0
    queue_ok: int = 0
    priority_ok: int = 0
    citation_ok: int = 0
    # sliced on the drift-affected tickets
    affected_n: int = 0
    affected_queue_ok: int = 0
    failures: list[str] = field(default_factory=list)

    def rates(self) -> dict:
        def r(a, b):
            return round(a / b, 4) if b else 0.0
        return {
            "n": self.n,
            "json_valid_rate": r(self.json_valid, self.n),
            "queue_accuracy": r(self.queue_ok, self.n),
            "priority_accuracy": r(self.priority_ok, self.n),
            "citation_accuracy": r(self.citation_ok, self.n),
            "affected_n": self.affected_n,
            "affected_queue_accuracy": r(self.affected_queue_ok, self.affected_n),
        }


def score_triage(model: TriageModel, truth: source.Source, affected: set[str],
                 sample: int | None = None) -> tuple[TriageScore, Usage]:
    """Run the triage model over the truth tickets and score against truth gold."""
    tickets = truth.tickets[: (sample or len(truth.tickets))]
    sc = TriageScore()
    total = Usage()
    for t in tickets:
        pred_text, usage = model.predict(t)
        total.add(usage)
        sc.n += 1
        ok, obj, why = parse_strict(pred_text)
        if not ok:
            if len(sc.failures) < 5:
                sc.failures.append(why)
            continue
        g = truth.gold[t["ticket_id"]]
        sc.json_valid += 1
        q_ok = obj["queue"] == g["queue"]
        sc.queue_ok += q_ok
        sc.priority_ok += obj["priority"] == g["priority"]
        sc.citation_ok += obj["policy_citation"] == g["policy_citation"]
        if t["ticket_id"] in affected:
            sc.affected_n += 1
            sc.affected_queue_ok += q_ok
    return sc, total


@dataclass
class RefundScore:
    n: int = 0
    correct: int = 0
    wrongly_approved: int = 0   # approved a refund the current policy forbids (the costly error)
    wrongly_denied: int = 0

    def rates(self) -> dict:
        def r(a, b):
            return round(a / b, 4) if b else 0.0
        return {
            "n": self.n,
            "accuracy": r(self.correct, self.n),
            "wrongly_approved": self.wrongly_approved,
            "wrongly_denied": self.wrongly_denied,
        }


def score_refunds(agent: RefundAgent, truth: source.Source) -> tuple[RefundScore, Usage]:
    """Score refund decisions over return-intent tickets against current truth."""
    sc = RefundScore()
    total = Usage()
    for t in truth.tickets:
        if t["intent"] != "return_intent":
            continue
        decision, usage = agent.decide_refund(t)
        total.add(usage)
        sc.n += 1
        truth_eligible = truth.gold[t["ticket_id"]]["refund_eligible"]
        if decision["refund_approved"] == truth_eligible:
            sc.correct += 1
        elif decision["refund_approved"] and not truth_eligible:
            sc.wrongly_approved += 1
        else:
            sc.wrongly_denied += 1
    return sc, total


def score_chat(chat: ChatAssistant, truth: source.Source, affected: set[str]) -> dict:
    """Chat correctness on the return-eligibility question, sliced on affected products."""
    return_tickets = [t for t in truth.tickets if t["intent"] == "return_intent"]
    n = ok = aff_n = aff_ok = 0
    total = Usage()
    for t in return_tickets:
        ans, usage = chat.answer_return_question(t["product_id"])
        total.add(usage)
        n += 1
        truth_eligible = truth.gold[t["ticket_id"]]["refund_eligible"]
        hit = ans["refund_eligible"] == truth_eligible
        ok += hit
        if t["ticket_id"] in affected:
            aff_n += 1
            aff_ok += hit
    return {
        "n": n,
        "accuracy": round(ok / n, 4) if n else 0.0,
        "affected_n": aff_n,
        "affected_accuracy": round(aff_ok / aff_n, 4) if aff_n else 0.0,
        "usage": total,
    }
