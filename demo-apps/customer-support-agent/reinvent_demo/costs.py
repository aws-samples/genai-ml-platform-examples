"""Token + cost accounting, and the three cost levers.

Baseline cost is on-demand real-time inference. The levers are applied in Phase 2 and
only compound BECAUSE the data is governed:

  prompt caching   the stable system prefix is cached; cached reads cost a fraction of
                   a fresh read. Only measurable when the prompt is governed and stable.
  batch inference  latency-tolerant work (overnight ticket triage) at a discount.
                   Only reliable when the inputs are versioned.
  distillation     a high-volume, look-alike workload served by a cheaper distilled
                   model. Only safe when there is a governed eval set to prove the
                   student meets the bar.

Prices in config.COST are ILLUSTRATIVE round numbers, not live pricing. Only the
relative movement across levers is the point.
"""

from __future__ import annotations

from dataclasses import dataclass

from . import config
from .consumers import Usage

C = config.COST


def _input_cost(tokens: int) -> float:
    return tokens / 1000 * C.input_per_1k


def _output_cost(tokens: int) -> float:
    return tokens / 1000 * C.output_per_1k


def ondemand_cost(u: Usage) -> float:
    """On-demand cost of a single call: all input billed at full rate."""
    return _input_cost(u.total_input()) + _output_cost(u.output_tokens)


def cached_cost(u: Usage, cache_hit: bool) -> float:
    """Cost with prompt caching applied to the stable system prefix.

    First call (miss) pays a write premium on the system prefix; subsequent calls (hit)
    read it at the cache-read rate. Context + input + output are unaffected.
    """
    if cache_hit:
        sys_cost = _input_cost(u.system_tokens) * C.cache_read_multiplier
    else:
        sys_cost = _input_cost(u.system_tokens) * C.cache_write_multiplier
    rest_in = _input_cost(u.context_tokens + u.input_tokens)
    return sys_cost + rest_in + _output_cost(u.output_tokens)


def batch_cost(u: Usage) -> float:
    """Batch inference: whole call at the batch discount."""
    return ondemand_cost(u) * C.batch_multiplier


def distilled_cost(u: Usage) -> float:
    """Distilled student model: per-token cost scaled down."""
    return ondemand_cost(u) * C.distilled_cost_ratio


# --------------------------------------------------------------------------
# Daily projection at AnyCompany scale
# --------------------------------------------------------------------------

# How the daily interactions split across the three workloads. Chat is the busiest,
# triage runs on every inbound ticket, refunds are a subset.
WORKLOAD_MIX = {"chat": 0.55, "triage": 0.35, "refund": 0.10}


@dataclass
class DailyProjection:
    workload: str
    calls_per_day: int
    per_call_input: int
    per_call_output: int
    cost_per_day: float
    billed_tokens_per_call: int      # input actually billed (caching discounts cached reads)
    lever: str = "none"

    def as_row(self) -> dict:
        return {
            "workload": self.workload,
            "lever": self.lever,
            "calls_per_day": self.calls_per_day,
            "tokens_per_day": (self.billed_tokens_per_call + self.per_call_output) * self.calls_per_day,
            "raw_tokens_per_day": (self.per_call_input + self.per_call_output) * self.calls_per_day,
            "cost_per_day": round(self.cost_per_day, 2),
        }


def project_daily(workload: str, per_call: Usage, lever: str = "none",
                  cache_hit_ratio: float = 0.0) -> DailyProjection:
    """Project one workload's daily cost from a representative per-call Usage."""
    calls = int(config.DAILY_INTERACTIONS * WORKLOAD_MIX[workload])
    billed_input = per_call.total_input()  # default: all input billed
    if lever == "none":
        unit = ondemand_cost(per_call)
    elif lever == "cache":
        # blend: cache_hit_ratio of calls hit the cache, the rest write/miss
        unit = (cache_hit_ratio * cached_cost(per_call, True)
                + (1 - cache_hit_ratio) * cached_cost(per_call, False))
        # Prompt caching bills the cached system prefix at a fraction on a hit, so the
        # BILLED input token count genuinely drops. Context + the ticket are always
        # billed in full; only the reused system prefix is discounted.
        effective_system = per_call.system_tokens * (
            cache_hit_ratio * C.cache_read_multiplier + (1 - cache_hit_ratio) * C.cache_write_multiplier
        )
        billed_input = int(per_call.context_tokens + per_call.input_tokens + effective_system)
    elif lever == "batch":
        unit = batch_cost(per_call)
    elif lever == "distill":
        unit = distilled_cost(per_call)
    else:
        raise ValueError(f"unknown lever {lever!r}")
    return DailyProjection(
        workload=workload,
        calls_per_day=calls,
        per_call_input=per_call.total_input(),
        per_call_output=per_call.output_tokens,
        cost_per_day=unit * calls,
        billed_tokens_per_call=billed_input,
        lever=lever,
    )


def representative_usage(total: Usage, n_calls: int) -> Usage:
    """Average a summed Usage over the calls that produced it -> a per-call profile."""
    if n_calls <= 0:
        return Usage()
    return Usage(
        system_tokens=total.system_tokens // n_calls,
        context_tokens=total.context_tokens // n_calls,
        input_tokens=total.input_tokens // n_calls,
        output_tokens=total.output_tokens // n_calls,
        # Billed model calls per decision. Never below one: a decision that was priced
        # at all was priced from at least one call, and a floor of zero would make a
        # cost row claim it charged for nothing.
        turns=max(1, total.turns // n_calls),
    )
