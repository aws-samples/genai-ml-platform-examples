"""Evidence records for the AIM363 scoreboard.

Every measurement the notebooks make is written here as a JSON record, so the Beat-5
scoreboard is DERIVED FROM EXECUTED CODE, not authored by hand. That is the whole
point of the closing slide: "numbers, not claims".

Two record kinds, because AIM363 measures two different things:

  Metric   a NUMBER with a unit, tagged current | governed. Correctness, drift
           detection time, tokens, $ per workload unit, cache hit ratio. The
           scoreboard pairs the current and governed values for the same key.

  Finding  a QUALITATIVE row with an outcome, for things that are not a number:
           "how many copies of the source exist", "how is drift detected". Outcome
           vocabulary is deliberately about the data architecture:

               GOOD      the governed behaviour we want
               BAD       the fragmented-world failure
               PARTIAL   works but manual / delayed / out-of-band

Adapted from the interop demo's evidence.py, extended with numeric metrics.
"""

from __future__ import annotations

import datetime as _dt
import json
from dataclasses import asdict, dataclass, field
from typing import Any

from . import config

# phases
CURRENT = "current"     # fragmented world, before the governed product
GOVERNED = "governed"   # after the single source

# finding outcomes
GOOD = "GOOD"
BAD = "BAD"
PARTIAL = "PARTIAL"

_SYMBOL = {GOOD: "[OK] ", BAD: "[BAD]", PARTIAL: "[~]  "}


@dataclass
class Metric:
    key: str
    label: str
    phase: str
    value: float
    unit: str = ""
    # lower_is_better flips how improvement is read (e.g. cost, drift-detection time)
    lower_is_better: bool = False
    detail: str = ""
    kind: str = "metric"
    mode: str = config.MODE
    ts: str = field(default_factory=lambda: _dt.datetime.now(_dt.timezone.utc).isoformat())

    def fmt(self) -> str:
        if self.unit == "$":
            v = f"${self.value:,.2f}"
        elif self.unit == "%":
            v = f"{self.value:.1f}%"
        elif self.unit in ("tokens", "count", "copies", "min"):
            v = f"{self.value:,.0f} {self.unit}".strip()
        else:
            v = f"{self.value:,.4g}{(' ' + self.unit) if self.unit else ''}"
        return v


@dataclass
class Finding:
    key: str
    claim: str
    outcome: str
    phase: str
    detail: str = ""
    kind: str = "finding"
    mode: str = config.MODE
    ts: str = field(default_factory=lambda: _dt.datetime.now(_dt.timezone.utc).isoformat())

    def line(self) -> str:
        sym = _SYMBOL.get(self.outcome, "[?]  ")
        out = f"{sym} ({self.phase}) {self.claim}"
        if self.detail:
            out += f"\n        -> {self.detail}"
        return out


def _path(kind: str, key: str, phase: str):
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in f"{kind}.{phase}.{key}")
    return config.EVIDENCE_DIR / f"{safe}.json"


def metric(key: str, label: str, phase: str, value: float, *, unit: str = "",
           lower_is_better: bool = False, detail: str = "", echo: bool = True) -> Metric:
    m = Metric(key=key, label=label, phase=phase, value=float(value), unit=unit,
               lower_is_better=lower_is_better, detail=detail)
    _path("metric", key, phase).write_text(json.dumps(asdict(m), indent=2, default=str))
    if echo:
        print(f"  {label:38s} [{phase:8s}] {m.fmt()}" + (f"  ({detail})" if detail else ""))
    return m


def finding(key: str, claim: str, outcome: str, phase: str, *, detail: str = "",
            echo: bool = True) -> Finding:
    f = Finding(key=key, claim=claim, outcome=outcome, phase=phase, detail=detail)
    _path("finding", key, phase).write_text(json.dumps(asdict(f), indent=2, default=str))
    if echo:
        print(f.line())
    return f


def load_all() -> tuple[list[Metric], list[Finding]]:
    metrics, findings = [], []
    for p in sorted(config.EVIDENCE_DIR.glob("*.json")):
        try:
            d = json.loads(p.read_text())
        except Exception:  # noqa: BLE001
            continue
        if d.get("kind") == "metric":
            metrics.append(Metric(**d))
        elif d.get("kind") == "finding":
            findings.append(Finding(**d))
    return metrics, findings


def reset() -> int:
    n = 0
    for p in config.EVIDENCE_DIR.glob("*.json"):
        p.unlink()
        n += 1
    return n


# --------------------------------------------------------------------------
# Scoreboard assembly -- pair current vs governed for each metric key
# --------------------------------------------------------------------------


def _delta_note(m_cur: Metric | None, m_gov: Metric | None) -> str:
    """"improved", "regressed" or "no change" for a current/governed pair.

    A direction is only claimed when the figures differ by enough to print. A $ row
    reports a whole percent, so a pair that rounds to 0% has no direction this board can
    defend: it read "regressed -0%" for $6.16 against $6.19, which is three cents of
    run-to-run token variance between two passes through the SAME code path, rendered as
    a red row with an explanation attached. "regressed -0%" is not a finding, and on the
    one slide titled "Numbers, not claims" it is the kind of thing an audience notices.

    Equality still reads "no change", as it always did; this only widens that to
    differences the printed figure cannot show.
    """
    if not (m_cur and m_gov):
        return ""
    lo = m_cur.lower_is_better or m_gov.lower_is_better
    if m_cur.value == m_gov.value:
        return "no change"
    better = (m_gov.value < m_cur.value) if lo else (m_gov.value > m_cur.value)
    arrow = "improved" if better else "regressed"
    if m_cur.unit == "$" and m_cur.value:
        pct = (m_cur.value - m_gov.value) / m_cur.value * 100
        # Rounds to zero at the precision shown, so the sign is noise.
        if f"{pct:+.0f}" in ("+0", "-0"):
            return "no change"
        return f"{arrow} {pct:+.0f}%"
    return arrow


# Canonical scoreboard order, following the talk's Beat-5 slide: correctness first,
# then drift-detection time, token volume, cost, cache hit ratio, then the
# data-architecture hygiene rows. Keys not listed here fall to the end in appearance
# order, so a new metric never silently disappears.
SCOREBOARD_ORDER = [
    "triage_affected_acc",
    "triage_overall_acc",
    "chat_affected_acc",
    "refund_accuracy",
    "refund_wrongly_approved",
    # aws mode only: what share of the correctness rows above was actually read out of
    # the model's output. Placed here deliberately because it qualifies them. Absent in
    # local mode (no records -> no row), so the local board is unchanged.
    "answer_provenance",
    "answer_consistency",
    "drift_detection_time",
    "daily_tokens",
    "daily_cost",
    "cache_hit_ratio",
    "source_copy_count",
]


def scoreboard() -> dict:
    """Group metrics by key into current/governed pairs, in canonical Beat-5 order."""
    metrics, findings = load_all()
    seen_order: list[str] = []
    by_key: dict[str, dict[str, Metric]] = {}
    labels: dict[str, str] = {}
    for m in metrics:
        if m.key not in by_key:
            by_key[m.key] = {}
            seen_order.append(m.key)
            labels[m.key] = m.label
        by_key[m.key][m.phase] = m

    rank = {k: i for i, k in enumerate(SCOREBOARD_ORDER)}
    order = sorted(by_key, key=lambda k: (rank.get(k, len(rank) + seen_order.index(k))))
    rows = []
    for k in order:
        cur = by_key[k].get(CURRENT)
        gov = by_key[k].get(GOVERNED)
        rows.append({
            "key": k,
            "label": labels[k],
            "current": cur.fmt() if cur else "-",
            "governed": gov.fmt() if gov else "-",
            "note": _delta_note(cur, gov),
        })
    return {"rows": rows, "findings": findings, "modes": sorted({m.mode for m in metrics})}


def render_scoreboard(title: str = "AnyCompany scoreboard") -> str:
    sb = scoreboard()
    out = [f"# {title}", ""]
    out.append("| Metric | Current (fragmented) | Governed (single source) | |")
    out.append("|---|---|---|---|")
    for r in sb["rows"]:
        out.append(f"| {r['label']} | {r['current']} | {r['governed']} | {r['note']} |")
    if sb["findings"]:
        out += ["", "## Data-architecture findings", ""]
        for f in sb["findings"]:
            out.append(f"- {_SYMBOL.get(f.outcome, '').strip()} **{f.phase}** — {f.claim}"
                       + (f" ({f.detail})" if f.detail else ""))
    modes = sb["modes"]
    if modes == ["local"]:
        out += ["", "> Rehearsal artefact — all records are mode=local (rule-based stand-ins)."]
    return "\n".join(out)


def print_console_scoreboard() -> None:
    sb = scoreboard()
    if not sb["rows"]:
        print("(no metrics recorded yet)")
        return
    wl = max(len(r["label"]) for r in sb["rows"]) + 2
    print(f"{'':{wl}}{'current':>16}{'governed':>16}   ")
    print("-" * (wl + 34))
    for r in sb["rows"]:
        note = f"   {r['note']}" if r["note"] else ""
        print(f"{r['label']:{wl}}{r['current']:>16}{r['governed']:>16}{note}")
