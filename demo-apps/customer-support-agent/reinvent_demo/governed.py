"""The governed data product: one versioned source, an evaluation gate, three subscribers.

This is the §2-3 whiteboard and demo Beats 2-3 as code. The three private copies
collapse into ONE product. A change to the source is not a fact that silently
propagates -- it is a *proposed version* that must clear an evaluation gate before any
consumer picks it up.

    owner publishes v2  ->  eval job runs automatically against the governed eval set
                        ->  a consumer that would regress is FLAGGED, not shipped
                        ->  the team retrains / refreshes (or accepts the delta with a
                            documented decision)
                        ->  the version is promoted; every consumer reads the same v2

The governed eval set lives inside the product: representative tickets with expected
outcomes. Without it, "quality did not drop" is an opinion. With it, drift is caught in
the time it takes the job to run -- minutes -- instead of in a pattern of customer
escalations.

In DEMO_MODE=aws this is where the SMUS data product / subscription / evaluation job
would be wired; local mode models the same control flow deterministically.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import config, consumers as C, source

# A consumer whose accuracy on the eval set falls below this is flagged by the gate.
EVAL_GATE_THRESHOLD = 0.95

# Illustrative: the governed eval job runs in minutes, not days.
DRIFT_DETECTION_MINUTES_GOVERNED = 8


@dataclass
class EvalResult:
    consumer: str
    metric: str
    score: float
    passed: bool
    detail: str = ""


@dataclass
class GateOutcome:
    proposed_version: str
    results: list[EvalResult] = field(default_factory=list)
    flagged: list[str] = field(default_factory=list)

    @property
    def clean(self) -> bool:
        return not self.flagged


class GovernedDataProduct:
    """One product, one version at a time, gated promotions.

    Consumers register once and always read `self.version`. `propose()` runs the gate;
    `promote()` remediates flagged consumers and advances the version.
    """

    def __init__(self, name: str, initial: source.Source):
        self.name = name
        self.version = initial.version
        self._sources = {initial.version: initial}
        self.chat: C.ChatAssistant | None = None
        self.triage: C.TriageModel | None = None
        self.refund: C.RefundAgent | None = None

    # -- subscription ------------------------------------------------------
    def subscribe_all(self) -> dict:
        """All three consumers subscribe to the current version. One source, three
        consumers -- the whole argument, in one call."""
        cur = self._sources[self.version]
        self.chat = C.ChatAssistant(cur)
        self.triage = C.TriageModel()
        self.triage.train(cur)
        self.refund = C.RefundAgent(cur)
        return {"version": self.version, "subscribers": ["chat", "triage", "refund"]}

    # -- the evaluation gate ----------------------------------------------
    def _eval_set(self, truth: source.Source, sample: int):
        return truth.tickets[:sample]

    def propose(self, new: source.Source, sample: int | None = None) -> GateOutcome:
        """Run the governed eval set against the NEW truth, WITHOUT promoting.

        Each consumer is scored as it stands today (still on the old version). A
        consumer that would regress below the threshold is flagged -- this is the drift
        being caught before rollout.
        """
        self._sources[new.version] = new
        sample = sample or config.SIZING.eval_sample
        affected = set(source.affected_tickets(new))
        out = GateOutcome(proposed_version=new.version)

        # triage: queue accuracy on the eval set graded against the NEW gold
        tri = C.TriageScore()
        for t in self._eval_set(new, sample):
            pred, _ = self.triage.predict(t)
            ok, obj, _ = C.parse_strict(pred)
            tri.n += 1
            if ok and obj["queue"] == new.gold[t["ticket_id"]]["queue"]:
                tri.queue_ok += 1
        tri_acc = tri.queue_ok / tri.n if tri.n else 0.0
        out.results.append(EvalResult("triage", "queue_accuracy", round(tri_acc, 4),
                                      tri_acc >= EVAL_GATE_THRESHOLD,
                                      f"trained on {self.triage.trained_version}"))

        # refund: decision accuracy on return tickets in the eval set
        r_n = r_ok = 0
        for t in self._eval_set(new, sample):
            if t["intent"] != "return_intent":
                continue
            d, _ = self.refund.decide_refund(t)
            r_n += 1
            if d["refund_approved"] == new.gold[t["ticket_id"]]["refund_eligible"]:
                r_ok += 1
        r_acc = r_ok / r_n if r_n else 1.0
        out.results.append(EvalResult("refund", "decision_accuracy", round(r_acc, 4),
                                      r_acc >= EVAL_GATE_THRESHOLD,
                                      f"tool cache {self.refund.snapshot_version}"))

        # chat: reads live, so re-indexing is part of promotion; scored post-refresh
        # in promote(). Here we note it tracks the source.
        out.results.append(EvalResult("chat", "reads_live_index", 1.0, True,
                                      "RAG re-index is part of promotion"))

        out.flagged = [r.consumer for r in out.results if not r.passed]
        return out

    def promote(self, new_version: str, remediate: bool = True) -> dict:
        """Advance to the new version, remediating flagged consumers first.

        This is the "no silent degradation" step: chat re-indexes, a flagged triage
        model is retrained, a stale refund tool is refreshed -- all against the same
        promoted version.
        """
        new = self._sources[new_version]
        actions = []
        if remediate:
            self.triage.train(new)
            actions.append("retrained triage")
            self.refund.set_tool_snapshot(new)
            actions.append("refreshed refund tool cache")
        self.chat.refresh(new)
        actions.append("re-indexed chat")
        self.version = new_version
        return {"version": self.version, "actions": actions}

    # -- scoring after promotion ------------------------------------------
    def score(self, truth: source.Source) -> dict:
        affected = set(source.affected_tickets(truth))
        tri_score, tri_usage = C.score_triage(self.triage, truth, affected)
        ref_score, ref_usage = C.score_refunds(self.refund, truth)
        chat_res = C.score_chat(self.chat, truth, affected)
        return {
            "triage": tri_score.rates(),
            "triage_usage": tri_usage,
            "refund": ref_score.rates(),
            "refund_usage": ref_usage,
            "chat": {k: v for k, v in chat_res.items() if k != "usage"},
            "chat_usage": chat_res["usage"],
        }
