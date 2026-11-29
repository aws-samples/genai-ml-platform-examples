"""Real inference for the three consumers, via Amazon Bedrock Converse.

This is the aws-mode serving layer. The three apps become real model calls, so the
scoreboard's tokens and cost are measured, not estimated. The drift story stays
authentic: it is the SAME model in every case; what differs is the DATA each app is
given.

    chat    (RAG)        Converse with the LIVE retrieved product description + policy
    triage  (fine-tune)  Converse with the description from the snapshot it indexed;
                         a stale snapshot -> stale routing. (A real JumpStart fine-tune
                         is built + planned in training.py behind a cost guard; for
                         eval we serve the instruction-following form so the gate runs
                         without a GPU, and staleness lives in the data as it would in
                         the weights.)
    refund  (tool use)   Converse where the "product lookup tool" returns the class
                         from the app's snapshot.

Prompt caching is applied to the stable system prefix via a Converse `cachePoint`
block, so cache reads are billed at a fraction -- the §4 lever, measured from the
returned usage. Batch + distillation are planned in costs.py / training.py.

Verified live in us-west-2: Converse answers on `us.amazon.nova-*` inference profiles
and returns real input/output token counts.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field

from . import config, consumers, demo_capture, source  # demo_capture: slide-16 artifact only

# Reuse the exact strict-JSON contract + parser from the local consumers.
TRIAGE_SYSTEM = consumers.TRIAGE_SYSTEM
CHAT_SYSTEM = consumers.CHAT_SYSTEM
parse_strict = consumers.parse_strict


@dataclass
class ConverseResult:
    text: str
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    # The toolUse/toolResult exchanges that happened during a tool-use loop, in
    # order. Empty for a plain `converse()` call and for any caller that builds a
    # ConverseResult without it (e.g. the converse_tool test fakes), so this field is
    # purely additive and changes no existing return shape. Each entry has keys
    # {"name", "tool_use_id", "input", "output"}. Captured for the Refunds demo
    # artifact (slide 17); never graded.
    tool_calls: list = field(default_factory=list)
    # How many Converse calls produced the token counts above. 1 for a plain call. A
    # tool-use loop bills every turn, so the counts are summed over `turns` and this is
    # how a cost row can say what it is charging for. It read 1 while the loop made two
    # calls, which under-reported the only path in this demo that uses tool use.
    turns: int = 1


def _runtime():
    return config.aws_client("bedrock-runtime")


def converse(system_text: str, user_text: str, *, model_id: str | None = None,
             cache_system: bool = False, max_tokens: int = 256,
             temperature: float = 0.0) -> ConverseResult:
    """One Converse call. Optionally mark the system prefix as a cache point.

    `cache_system=True` appends a cachePoint after the system block, so a repeated
    stable prefix is billed as a cache read on subsequent calls. Usage fields
    cacheReadInputTokens / cacheWriteInputTokens are surfaced when the model reports
    them (Nova and Claude do).
    """
    rt = _runtime()
    system = [{"text": system_text}]
    if cache_system:
        system.append({"cachePoint": {"type": "default"}})
    resp = rt.converse(
        modelId=model_id or config.AWS.bedrock_model_id,
        system=system,
        messages=[{"role": "user", "content": [{"text": user_text}]}],
        inferenceConfig={"maxTokens": max_tokens, "temperature": temperature},
    )
    usage = resp.get("usage", {})
    text = resp["output"]["message"]["content"][0]["text"]
    return ConverseResult(
        text=text,
        input_tokens=usage.get("inputTokens", 0),
        output_tokens=usage.get("outputTokens", 0),
        cache_read_tokens=usage.get("cacheReadInputTokens", 0) or 0,
        cache_write_tokens=usage.get("cacheWriteInputTokens", 0) or 0,
    )


def measure_prefix_cache(stable_prefix: str, probe_user_text: str, *,
                         max_tokens: int = 40, warm_attempts: int = 2,
                         pause_s: float = 2.0) -> dict:
    """Measure what prompt caching actually does for `stable_prefix`, and WHY.

    Returns a dict the notebook prints and conditionally records:
      eligible        prefix meets the model's minimum checkpoint length
      min_tokens      that minimum, from config.cache_min_prefix_tokens()
      approx_tokens   estimated prefix length (consumers.est_tokens)
      cold / warm     the two ConverseResults (warm is None when not eligible)
      cached_tokens   cacheReadInputTokens on the warm call
      hit_ratio       cached / (cached + warm input), 0.0 when nothing was cached
      reason          plain-English account of the outcome

    Why the eligibility check comes FIRST, before any call: a prefix shorter than the
    model's minimum is not cached, yet the call succeeds and the response still reports
    cacheWriteInputTokens. The observable result is a permanent cacheRead=0, which looks
    identical to caching being broken. Reporting a 0% hit ratio as a measurement in that
    situation is the same error as grading an unreadable answer against ground truth: it
    publishes a number whose real meaning is "this was never measured". So when the prefix
    is ineligible, NO call is made and no ratio is produced -- only the reason.

    Why a warm call may legitimately miss even when eligible: per the Bedrock docs, a cache
    entry lives on the server that handled the write, and a request sent before an
    identical one has started its response writes a new entry instead of reading one. Two
    back-to-back calls can therefore both write. `warm_attempts` retries once after a short
    pause rather than reporting that race as a 0% hit ratio.
    """
    min_tokens = config.cache_min_prefix_tokens()
    approx = consumers.est_tokens(stable_prefix)
    out = {"eligible": approx >= min_tokens, "min_tokens": min_tokens,
           "approx_tokens": approx, "cold": None, "warm": None,
           "cached_tokens": 0, "hit_ratio": 0.0, "reason": ""}

    if not out["eligible"]:
        out["reason"] = (
            f"prefix is ~{approx} tokens, below the {min_tokens}-token minimum this model "
            f"requires per cache checkpoint, so Bedrock does not cache it. The call would "
            f"still succeed and still report a cache WRITE, but no call can ever read it. "
            f"Not measured: there is nothing to measure until the prefix is longer.")
        return out

    import time

    out["cold"] = converse(stable_prefix, probe_user_text, cache_system=True,
                           max_tokens=max_tokens)
    warm = None
    for attempt in range(max(1, warm_attempts)):
        if attempt:
            time.sleep(pause_s)  # let the write land before reading it back
        warm = converse(stable_prefix, probe_user_text, cache_system=True,
                        max_tokens=max_tokens)
        if warm.cache_read_tokens:
            break
    out["warm"] = warm
    out["cached_tokens"] = warm.cache_read_tokens
    denom = warm.cache_read_tokens + warm.input_tokens
    out["hit_ratio"] = (warm.cache_read_tokens / denom) if denom else 0.0

    if warm.cache_read_tokens:
        out["reason"] = (f"{warm.cache_read_tokens} of {denom} input tokens served from "
                         f"cache on the warm call")
    else:
        out["reason"] = (
            "prefix is long enough to cache and the cold call reported a write, but the "
            "warm call still read 0. A cache entry is held by the server that wrote it and "
            "expires on a 5-minute TTL, so a retry on another server, or a second call "
            "racing the first, writes again instead of reading. Re-running the cell "
            "usually resolves it.")
    return out


def _result_from_response(resp: dict) -> ConverseResult:
    """Build a ConverseResult from a raw Converse response, reading usage the way
    `converse` does so cost/usage reads identically. Text is the first text block if
    present, else empty (a tool_use turn carries no text)."""
    usage = resp.get("usage", {})
    content = resp.get("output", {}).get("message", {}).get("content", []) or []
    text = ""
    for block in content:
        if "text" in block:
            text = block["text"]
            break
    return ConverseResult(
        text=text,
        input_tokens=usage.get("inputTokens", 0),
        output_tokens=usage.get("outputTokens", 0),
        cache_read_tokens=usage.get("cacheReadInputTokens", 0) or 0,
        cache_write_tokens=usage.get("cacheWriteInputTokens", 0) or 0,
    )


def converse_tool(system_text: str, user_text: str, tool_config: dict,
                  tool_impl: Callable[[str, dict], dict], *, model_id: str | None = None,
                  max_tokens: int = 300, max_turns: int = 3) -> tuple[str, ConverseResult]:
    """One Converse tool-use loop.

    Passes `toolConfig=tool_config` to the runtime Converse call (same runtime accessor
    `converse` uses). Starts with the user turn; while the response `stopReason` is
    "tool_use", extracts each `toolUse` content block ({"toolUseId", "name", "input"}),
    calls `tool_impl(name, input)` for the requested tool, appends the assistant tool_use
    turn to the history, and replies with a user message carrying a `toolResult` block
    ({"toolUseId", "content": [{"json": ...}]}), per the Bedrock Converse tool-use
    contract. The loop ends when the model returns a final text turn
    (`stopReason != "tool_use"`) or `max_turns` is reached (guarding against an infinite
    loop).

    Returns `(final_text, result)`, where `final_text` is the model's final text ("" if
    none) and `result` is a `ConverseResult` whose text comes from the last turn and
    whose token counts are SUMMED OVER EVERY TURN, with `turns` recording how many.
    Bedrock bills each Converse call separately, so one refund decision through this loop
    costs at least two calls; reporting only the last turn's usage under-stated the one
    path in this demo that uses tool use, and the cost row that read it was wrong in the
    direction that flatters the demo.

    The SDK is obtained lazily via the same `_runtime()` accessor `converse` uses, so
    local mode never triggers boto3.
    """
    rt = _runtime()
    system = [{"text": system_text}]
    messages: list[dict] = [{"role": "user", "content": [{"text": user_text}]}]
    tool_log: list[dict] = []  # toolUse/toolResult exchanges, for the demo artifact (slide 17)

    resp = rt.converse(
        modelId=model_id or config.AWS.bedrock_model_id,
        system=system,
        messages=messages,
        toolConfig=tool_config,
        inferenceConfig={"maxTokens": max_tokens, "temperature": 0.0},
    )
    result = _result_from_response(resp)

    turns = 0
    while resp.get("stopReason") == "tool_use" and turns < max_turns:
        turns += 1
        message = resp.get("output", {}).get("message", {})
        content = message.get("content", []) or []
        # Append the assistant tool_use turn before replying, per the Converse contract.
        messages.append({"role": message.get("role", "assistant"), "content": content})

        tool_results = []
        for block in content:
            use = block.get("toolUse")
            if not use:
                continue
            observation = tool_impl(use.get("name", ""), use.get("input", {}) or {})
            tool_log.append({
                "name": use.get("name", ""),
                "tool_use_id": use.get("toolUseId", ""),
                "input": use.get("input", {}) or {},
                "output": observation,
            })
            tool_results.append({
                "toolResult": {
                    "toolUseId": use.get("toolUseId"),
                    "content": [{"json": observation}],
                }
            })

        messages.append({"role": "user", "content": tool_results})
        resp = rt.converse(
            modelId=model_id or config.AWS.bedrock_model_id,
            system=system,
            messages=messages,
            toolConfig=tool_config,
            inferenceConfig={"maxTokens": max_tokens, "temperature": 0.0},
        )
        # Bedrock bills every Converse call, and this loop makes at least two: the turn
        # that asks for the tool, then the turn that reads the toolResult. `result` was
        # overwritten here, so the usage reported was the final turn's alone and the
        # first call was free as far as the cost model could tell. The text still comes
        # from the last turn, which is the only one that carries an answer.
        latest = _result_from_response(resp)
        latest.input_tokens += result.input_tokens
        latest.output_tokens += result.output_tokens
        latest.cache_read_tokens += result.cache_read_tokens
        latest.cache_write_tokens += result.cache_write_tokens
        latest.turns = result.turns + 1
        result = latest

    result.tool_calls = tool_log
    return result.text, result


def _usage_from(res: ConverseResult, system_tokens_hint: int) -> consumers.Usage:
    """Map a Converse result into the Usage shape the cost model already understands.

    Bedrock reports total input tokens, not the system/context/input split. We record
    the whole input as context_tokens and carry the system-prefix size as a hint (from
    the known prompt) so the caching lever can still reason about the stable prefix.
    """
    context = max(0, res.input_tokens - system_tokens_hint)
    return consumers.Usage(
        system_tokens=min(system_tokens_hint, res.input_tokens),
        context_tokens=context,
        input_tokens=0,
        output_tokens=res.output_tokens,
        # Carried so a cost row can say how many billed calls it is charging for. One
        # for a plain `converse`, more for a tool-use loop.
        turns=getattr(res, "turns", 1) or 1,
    )


# --------------------------------------------------------------------------
# 1. Chat assistant (RAG)
# --------------------------------------------------------------------------


def chat_answer(product: dict, policy_text: str, question: str = "Can I return this item?",
                cache: bool = True) -> tuple[dict, consumers.Usage]:
    """Answer a return-eligibility question from the retrieved (live) description."""
    ctx = (f"PRODUCT DESCRIPTION\n{product['description']}\n\n"
           f"RETURN POLICY\n{policy_text[:600]}\n\n"
           f"QUESTION\n{question}\n\n"
           "A refund to the original payment method is available ONLY for items whose "
           "description says returns/refunds are accepted within a window (standard "
           "returns). Final-sale, warranty-only, and hazmat items are NOT refund-"
           "eligible even if they can be serviced another way. Answer in one line, then "
           'on a new line output STRICT JSON: {"refund_eligible": true|false}.')
    res = converse(CHAT_SYSTEM, ctx, cache_system=cache, max_tokens=120)
    got = _extract_bool(res.text, "refund_eligible")
    ans = {"product_id": product["product_id"], "return_class": product["return_class"],
           "refund_eligible": got.value, "answer_how": got.how,
           "message": summary_line(res.text),
           "source_version": product.get("_version", "?")}
    return ans, _usage_from(res, consumers.est_tokens(CHAT_SYSTEM))


# --------------------------------------------------------------------------
# 2. Triage model
# --------------------------------------------------------------------------


def triage_classify(ticket: dict, indexed_product: dict, policy_index: str,
                    cache: bool = True) -> tuple[str, consumers.Usage]:
    """Route a ticket. `indexed_product` is the description from the app's snapshot --
    stale snapshot -> stale class -> stale route."""
    user = (f"POLICY INDEX\n{policy_index[:1200]}\n\n"
            f"PRODUCT (as indexed)\n{indexed_product['description']}\n\n"
            f"CUSTOMER CONTEXT\ncustomer_tier={ticket['customer_tier']}; "
            f"repeat_contact_count={ticket['repeat_contact_count']}\n\n"
            f"TICKET\n{ticket['transcript']}\n\nTRIAGE JSON:")
    res = converse(TRIAGE_SYSTEM, user, cache_system=cache, max_tokens=80)
    text = _extract_json_object(res.text)

    # Demo artifact (slide 16), same capture the endpoint path makes.
    #
    # Beat 1 needs ONE ticket routed from two snapshots, and only the endpoint path
    # recorded anything. The current-state pass runs with `backends=None`, so triage comes
    # through HERE, which meant every captured route was from the governed pass: 265
    # records and zero divergence, and Beat 1 had nothing to pair. The stale route is half
    # the beat, so it has to be on record too.
    #
    # Best-effort for DISPLAY only, mirroring apps.triage_classify_qwen: a capture error is
    # recorded as data and never raised, so the graded answer above is unaffected.
    indexed = demo_capture.indexed_product_from(indexed_product)
    try:
        parsed_ok, decision, why = parse_strict(text)
        demo_capture.capture_triage_route(
            ticket, indexed, decision if parsed_ok else None,
            raw_text=res.text, parse_reason=why,
            endpoint_name="(Bedrock Converse, no endpoint)")
    except Exception as exc:  # noqa: BLE001  display-only; reason recorded as data
        demo_capture.capture_triage_route(
            ticket, indexed, None, raw_text=res.text,
            capture_error=f"{type(exc).__name__}: {exc}"[:200])
    return text, _usage_from(res, consumers.est_tokens(TRIAGE_SYSTEM))


# --------------------------------------------------------------------------
# 3. Refund agent (tool use)
# --------------------------------------------------------------------------


def refund_decide(ticket: dict, tool_product: dict, policy_text: str,
                  cache: bool = True,
                  model_id: str | None = None) -> tuple[dict, consumers.Usage]:
    """Decide a refund. `tool_product` is what the agent's product-lookup tool returned
    from ITS snapshot.

    `model_id` overrides the configured model for this one call. It exists so the
    distillation lever can MEASURE the student instead of assuming it: the saving is
    normally modelled by scaling the teacher's token count, but a smaller model is not
    just cheaper per token, it answers at a different length. Running the same workload on
    `config.AWS.distill_model_id` gives the student's real input/output counts.
    """
    tool_obs = json.dumps({"product_id": tool_product["product_id"],
                           "return_class": tool_product["return_class"]})
    system = ("You are AnyCompany's refund agent. Decide whether to approve a refund "
              "using the tool observation and policy. A refund is approved ONLY when the "
              f"return class is {config.REFUNDABLE_CLASS}. Answer in one line, then a new line with "
              'STRICT JSON: {"refund_approved": true|false}.')
    user = (f"TOOL product_lookup -> {tool_obs}\n\n"
            f"RETURN POLICY\n{policy_text[:500]}\n\nTICKET\n{ticket['transcript']}")
    res = converse(system, user, model_id=model_id, cache_system=cache, max_tokens=100)
    got = _extract_bool(res.text, "refund_approved")
    decision = {"ticket_id": ticket["ticket_id"], "product_id": ticket["product_id"],
                "refund_approved": got.value, "answer_how": got.how,
                "reason": summary_line(res.text, prefer_prose=True),
                # The class this path handed the model, so both refund paths report the
                # fact the decision rests on. Keys stay identical between them, which is
                # what lets aws_run swap one for the other.
                "return_class": str(tool_product.get("return_class", "") or ""),
                "tool_snapshot_version": tool_product.get("_version", "?")}
    return decision, _usage_from(res, consumers.est_tokens(system))


# --------------------------------------------------------------------------
# parsing helpers -- models are chatty; extract the contract robustly
# --------------------------------------------------------------------------


def _is_json_object(line: str) -> bool:
    """Is this line nothing but a JSON object? Then it is a verdict, not a reason."""
    s = line.strip()
    if not (s.startswith("{") and s.endswith("}")):
        return False
    try:
        return isinstance(json.loads(s), dict)
    except ValueError:
        return False


def summary_line(text: str, *, limit: int = 200, prefer_prose: bool = False) -> str:
    """The model's own stated conclusion, as one line, with any reasoning preamble removed.

    Every `reason` / `message` field in this package took the first line of the raw text
    and capped it, which assumes the first line is the answer. With a reasoning model it is
    not. The refund decision came back as

        <thinking>The product lookup shows that the return class is 'hazmat_no_ship',
        which means it is not eligible for a standard refund as per the policy. Therefore,
        the refund request will be denied.</thi

    all on one line, so the field held a truncated preamble and the sentence the model
    actually concluded with was discarded. The verdict itself is unaffected, because
    `_extract_bool` reads the whole text, but this string is what reaches a slide.

    The preamble is removed, not rewritten: a `<thinking>` block is dropped and the first
    real line after it is returned. When the block is unterminated, or nothing follows it,
    the original first line is returned instead, truncated as before. Showing a preamble
    is worse than showing nothing only if the alternative is inventing a conclusion, and
    this never does.
    """
    raw = str(text or "").strip()
    if not raw:
        return ""
    # Named tags a reasoning model wraps its scratchpad in. `thinking` is what Nova emits
    # here; the others cost nothing to cover and are the common spellings.
    stripped = re.sub(r"<\s*(thinking|think|reasoning|scratchpad)\s*>.*?<\s*/\s*\1\s*>",
                      " ", raw, flags=re.IGNORECASE | re.DOTALL)
    lines = [line.strip() for line in stripped.splitlines() if line.strip()]

    if prefer_prose:
        # The refund prompts ask for a line of reasoning THEN strict JSON, and the model
        # frequently returns the JSON alone. That produced
        #     reason  {"refund_approved": false}
        # which is the verdict restated, not a reason for it. Callers that want a REASON
        # get prose or nothing: an empty string reads as "the model gave no stated
        # reason", and the governed facts that justify the decision are reported
        # separately. Restating the verdict as its own justification is circular.
        prose = [line for line in lines if not _is_json_object(line)]
        return prose[0][:limit] if prose else ""

    for line in lines:
        return line[:limit]
    return raw.splitlines()[0][:limit]


def _extract_json_object(text: str) -> str:
    """Pull the first {...} out of a possibly chatty response, normalised to the
    triage contract so parse_strict can grade it. Falls back to the raw text."""
    m = re.search(r"\{.*\}", text, flags=re.DOTALL)
    if not m:
        return text.strip()
    try:
        obj = json.loads(m.group(0))
    except json.JSONDecodeError:
        return m.group(0)
    keep = {k: obj[k] for k in ("queue", "priority", "policy_citation") if k in obj}
    return json.dumps(keep, separators=(",", ":"))


# How an answer was obtained. Recorded per call and reported per phase, so a run where
# the model contributed little is visible on the scoreboard instead of silent.
HOW_JSON = "json"                  # parsed from the model's own STRICT JSON object
HOW_HEURISTIC = "heuristic"        # read off unambiguous phrasing in the model's prose
HOW_UNDETERMINED = "undetermined"  # the model gave us no answer we can score

# Phrases that settle the question on their own, checked before the verdict-word scan.
_STRONG_NEGATIVE = re.compile(
    r"\bineligible\b|\bnon-?refundable\b|\bfinal sale\b|\bno returns\b", re.I
)
# The words a verdict is expressed with, and the negators that flip one.
_VERDICT_WORD = re.compile(r"\b(eligible|approved|refundable)\b", re.I)
_NEGATOR = re.compile(r"\b(not|no|never|cannot|can't|isn't|won't|denied|decline[sd]?)\b|\bnon-?", re.I)
_NEGATION_WINDOW = 30  # chars before the verdict word that a negator may sit in


@dataclass
class BoolAnswer:
    """A yes/no answer from the model, plus how we arrived at it.

    `value is None` means the model's output did not yield an answer. Callers put that
    None straight into the answer dict: comparing it to a gold bool is False, so an
    undetermined answer is scored as INCORRECT -- the same treatment
    consumers.parse_strict already gives malformed triage output.

    There is deliberately no `default` parameter. This function used to accept one, and
    every caller passed `product["return_class"] == "standard_30d"` -- which is exactly
    how source._gold_for_ticket computes the gold answer. An unparseable response was
    therefore scored as correct-for-the-snapshot-it-read, so chat and refund accuracy
    could look clean with the model contributing nothing at all. Never reintroduce it.
    """

    value: bool | None
    how: str

    @property
    def from_model(self) -> bool:
        return self.how != HOW_UNDETERMINED


def _extract_bool(text: str, key: str) -> BoolAnswer:
    """Read a boolean verdict out of a model response. Never guesses."""
    m = re.search(r"\{.*\}", text, flags=re.DOTALL)
    if m:
        try:
            obj = json.loads(m.group(0))
            if key in obj and isinstance(obj[key], (bool, int)):
                return BoolAnswer(bool(obj[key]), HOW_JSON)
        except json.JSONDecodeError:
            pass

    if _STRONG_NEGATIVE.search(text):
        return BoolAnswer(False, HOW_HEURISTIC)

    # Find the verdict word, then look just behind it for a negator. Matching negation
    # by position rather than by literal is what fixes the original bug: the old code
    # tested for the literal "not eligible", so "not refund-eligible" fell through to a
    # bare substring check on "eligible" and came back TRUE.
    v = _VERDICT_WORD.search(text)
    if v:
        window = text[max(0, v.start() - _NEGATION_WINDOW):v.start()]
        return BoolAnswer(not _NEGATOR.search(window), HOW_HEURISTIC)

    return BoolAnswer(None, HOW_UNDETERMINED)
