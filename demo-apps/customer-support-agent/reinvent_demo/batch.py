"""Live Bedrock batch inference -- the §4 batch lever for the triage workload.

Ticket triage is latency-tolerant: it can run overnight over versioned inputs. Batch
inference is billed at a discount to on-demand, and it is *reliable* precisely because
the governed product gives it a fixed, versioned input set. This module builds the
batch job for real, behind the DEMO_RUN_BATCH cost guard.

    build_manifest(...)   -> Nova InvokeModel-format JSONL (recordId + modelInput)
    submit(...)           -> uploads the manifest and calls CreateModelInvocationJob
                             (only when DEMO_RUN_BATCH=1 and a batch role is set)
    poll(...)             -> waits for the job, returns status
    score_output(...)     -> reads the output JSONL and grades queue accuracy

With the guard off, `submit` returns a PLAN: the exact request it would make, the S3
locations, and the projected cost, changing nothing.

Bedrock batch requires the model's InvokeModel body (NOT the Converse shape). For
Amazon Nova that is the messages-v1 schema.
"""

from __future__ import annotations

import json
import time
from typing import Any

from . import bedrock, config, costs, source

# Bedrock batch requires a minimum number of records per job.
MIN_BATCH_RECORDS = 100


def _model_input(system_text: str, user_text: str, max_tokens: int = 80) -> dict:
    """Nova InvokeModel (messages-v1) body -- the batch record's modelInput."""
    return {
        "schemaVersion": "messages-v1",
        "system": [{"text": system_text}],
        "messages": [{"role": "user", "content": [{"text": user_text}]}],
        "inferenceConfig": {"maxTokens": max_tokens, "temperature": 0.0},
    }


def build_manifest(v2: source.Source, products: dict[str, dict], limit: int | None = None) -> list[dict]:
    """One batch record per ticket: the triage prompt as a Nova modelInput."""
    pidx = source.policy_index(v2)
    tickets = v2.tickets[: (limit or len(v2.tickets))]
    records = []
    for t in tickets:
        prod = products.get(t["product_id"], {})
        desc = prod.get("description", "")
        user = (f"POLICY INDEX\n{pidx[:1200]}\n\nPRODUCT (as indexed)\n{desc}\n\n"
                f"CUSTOMER CONTEXT\ncustomer_tier={t['customer_tier']}; "
                f"repeat_contact_count={t['repeat_contact_count']}\n\n"
                f"TICKET\n{t['transcript']}\n\nTRIAGE JSON:")
        records.append({"recordId": t["ticket_id"],
                        "modelInput": _model_input(bedrock.TRIAGE_SYSTEM, user)})
    return records


def _s3_uris(job_name: str) -> tuple[str, str, str, str]:
    cfg = config.AWS
    base = f"{cfg.prefix}/batch/{job_name}"
    in_key = f"{base}/input/triage.jsonl"
    out_prefix = f"{base}/output/"
    return (f"s3://{cfg.bucket}/{in_key}", f"s3://{cfg.bucket}/{out_prefix}", in_key, out_prefix)


def submit(records: list[dict], job_name: str | None = None) -> dict:
    """Upload the manifest and submit the batch job -- guarded by DEMO_RUN_BATCH.

    Returns a plan (no spend) unless the guard is on AND a batch role is configured.
    """
    cfg = config.AWS
    job_name = job_name or f"aim363-triage-{int(time.time())}"
    input_uri, output_uri, in_key, _ = _s3_uris(job_name)
    plan = {
        "job_name": job_name,
        "model_id": cfg.bedrock_model_id,
        "records": len(records),
        "input_uri": input_uri,
        "output_uri": output_uri,
        "role_arn": cfg.batch_role_arn or "<DEMO_BATCH_ROLE_ARN unset>",
        "guard": {"DEMO_RUN_BATCH": cfg.run_batch},
        "submitted": False,
    }
    if len(records) < MIN_BATCH_RECORDS:
        plan["warning"] = (f"Bedrock batch needs >= {MIN_BATCH_RECORDS} records; "
                           f"have {len(records)}. Increase the ticket count.")
    if not cfg.run_batch:
        plan["reason_not_submitted"] = "DEMO_RUN_BATCH is not set (cost guard)"
        return plan
    if not cfg.batch_role_arn:
        plan["reason_not_submitted"] = "DEMO_BATCH_ROLE_ARN is not set"
        return plan

    # --- real submission ---
    s3 = config.aws_client("s3")
    body = "\n".join(json.dumps(r) for r in records).encode()
    s3.put_object(Bucket=cfg.bucket, Key=in_key, Body=body)
    br = config.aws_client("bedrock")
    resp = br.create_model_invocation_job(
        jobName=job_name,
        roleArn=cfg.batch_role_arn,
        modelId=cfg.bedrock_model_id,
        inputDataConfig={"s3InputDataConfig": {"s3Uri": input_uri}},
        outputDataConfig={"s3OutputDataConfig": {"s3Uri": output_uri}},
    )
    plan["submitted"] = True
    plan["job_arn"] = resp.get("jobArn")
    return plan


def poll(job_arn: str, timeout_s: int = 1800, interval_s: int = 30) -> dict:
    """Wait for a submitted batch job to reach a terminal state."""
    br = config.aws_client("bedrock")
    deadline = time.time() + timeout_s
    status = "Submitted"
    while time.time() < deadline:
        got = br.get_model_invocation_job(jobIdentifier=job_arn)
        status = got.get("status")
        if status in ("Completed", "Failed", "Stopped", "PartiallyCompleted", "Expired"):
            return {"status": status, "message": got.get("message"),
                    "outputDataConfig": got.get("outputDataConfig")}
        time.sleep(interval_s)
    return {"status": status, "message": "timed out waiting"}


def reattach(job_arn: str, v2: source.Source | None = None) -> dict:
    """Re-attach to a previously-submitted batch job by ARN and summarise it.

    For the demo: run the batch job once ahead of time, then in the room point at its
    ARN to show a REAL completed job -- its status, model, record count, the output S3
    location, and (if v2 is given and it Completed) the graded queue accuracy -- without
    resubmitting or waiting. Resolves the output URI from the job itself, so you do not
    have to remember where it landed.

    Set DEMO_BATCH_JOB_ARN to avoid pasting the ARN into the notebook.
    """
    job_arn = job_arn or config._env("DEMO_BATCH_JOB_ARN")
    if not job_arn:
        return {"error": "no job ARN given and DEMO_BATCH_JOB_ARN is unset"}
    br = config.aws_client("bedrock")
    try:
        got = br.get_model_invocation_job(jobIdentifier=job_arn)
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"[:200], "job_arn": job_arn}

    out_uri = ((got.get("outputDataConfig") or {}).get("s3OutputDataConfig") or {}).get("s3Uri")
    summary = {
        "job_arn": job_arn,
        "job_name": got.get("jobName"),
        "status": got.get("status"),
        "model_id": got.get("modelId"),
        "input_uri": ((got.get("inputDataConfig") or {}).get("s3InputDataConfig") or {}).get("s3Uri"),
        "output_uri": out_uri,
        "submit_time": str(got.get("submitTime")),
        "end_time": str(got.get("endTime")),
        "message": got.get("message"),
    }
    if v2 is not None and got.get("status") in ("Completed", "PartiallyCompleted") and out_uri:
        try:
            summary["scored"] = score_output(out_uri, v2)
        except Exception as exc:  # noqa: BLE001
            summary["score_error"] = f"{type(exc).__name__}: {exc}"[:200]
    return summary


def score_output(output_uri: str, v2: source.Source) -> dict:
    """Read a completed job's output JSONL from S3 and grade queue accuracy.

    Bedrock writes <output>/<jobId>/<input-filename>.out with one line per record:
    {"recordId": ..., "modelOutput": {... Nova response ...}}.
    """
    from urllib.parse import urlparse

    from .aws_run import _grade_queue

    s3 = config.aws_client("s3")
    u = urlparse(output_uri)
    bucket, prefix = u.netloc, u.path.lstrip("/")
    keys = []
    token = None
    while True:
        kw = {"Bucket": bucket, "Prefix": prefix}
        if token:
            kw["ContinuationToken"] = token
        resp = s3.list_objects_v2(**kw)
        keys += [o["Key"] for o in resp.get("Contents", []) if o["Key"].endswith(".jsonl.out")]
        token = resp.get("NextContinuationToken")
        if not token:
            break

    affected = set(source.affected_tickets(v2))
    n = ok = aff_n = aff_ok = 0
    # How each answer was read, same vocabulary as aws_run.run_pass: strict | lenient |
    # unparsed. Counting it is the honesty rule for this path too -- a batch whose queues
    # were mostly recovered by regex, or not recovered at all, must be visible rather than
    # just looking like low accuracy.
    prov: dict[str, int] = {"strict": 0, "lenient": 0, "unparsed": 0}
    # Real token usage, which Bedrock reports per record as
    # modelOutput.usage {inputTokens, outputTokens, totalTokens}. Worth aggregating
    # because the cost projection otherwise has to GUESS the triage token profile, and the
    # guess it used was the prompt-cache lever's stable prefix -- a different, much larger
    # prompt than the batch manifest sends. Measuring it here is the only way the batch
    # row on the scoreboard reflects the job that actually ran.
    tok_in = tok_out = tok_n = 0
    for key in keys:
        body = s3.get_object(Bucket=bucket, Key=key)["Body"].read().decode()
        for line in body.splitlines():
            if not line.strip():
                continue
            rec = json.loads(line)
            rid = rec.get("recordId")
            out = rec.get("modelOutput") or {}
            usage = out.get("usage") or {}
            if usage:
                tok_in += int(usage.get("inputTokens", 0) or 0)
                tok_out += int(usage.get("outputTokens", 0) or 0)
                tok_n += 1
            text = _nova_output_text(out)
            gold = v2.gold.get(rid)
            if gold is None:
                continue
            n += 1
            # _grade_queue returns (hit, how). It was read as a bare bool here, so scoring
            # a completed job raised "unsupported operand type(s) for +=: 'int' and 'tuple'"
            # -- after the batch had already been submitted and billed.
            hit, how = _grade_queue(text, gold["queue"])
            ok += hit
            prov[how] = prov.get(how, 0) + 1
            if rid in affected:
                aff_n += 1
                aff_ok += hit
    return {"records": n, "queue_accuracy": round(ok / n, 4) if n else 0.0,
            "affected_n": aff_n,
            "affected_queue_accuracy": round(aff_ok / aff_n, 4) if aff_n else 0.0,
            "provenance": prov,
            "read_from_model": round((prov["strict"] + prov["lenient"]) / n, 4) if n else 0.0,
            "usage": {"records_with_usage": tok_n,
                      "mean_input_tokens": round(tok_in / tok_n, 1) if tok_n else 0,
                      "mean_output_tokens": round(tok_out / tok_n, 1) if tok_n else 0,
                      "total_input_tokens": tok_in, "total_output_tokens": tok_out}}


def measured_usage(scored: dict) -> "costs.Usage | None":
    """The per-call `costs.Usage` a completed batch job actually consumed, or None.

    Built from the mean per-record tokens Bedrock reported, so the triage row of the cost
    projection describes the job that ran rather than an assumed prompt. Returns None when
    the output carried no usage (an older job, or a failed one), so the caller can fall
    back and SAY it fell back rather than quietly projecting from a guess.

    Everything lands in `context_tokens`: the batch prompt is sent whole, with no cache
    point, so there is no separately-billed stable prefix to model. Putting it in
    `system_tokens` would make it look cacheable to the cache lever, which it is not.
    """
    u = (scored or {}).get("usage") or {}
    if not u.get("records_with_usage"):
        return None
    return costs.Usage(
        system_tokens=0,
        context_tokens=int(round(u["mean_input_tokens"])),
        input_tokens=0,
        output_tokens=int(round(u["mean_output_tokens"])),
    )


def _nova_output_text(model_output: dict) -> str:
    try:
        return model_output["output"]["message"]["content"][0]["text"]
    except (KeyError, IndexError, TypeError):
        return json.dumps(model_output)[:200]


def cost_projection(records: list[dict], per_call: costs.Usage) -> dict:
    """On-demand vs batch cost for the triage workload at this record count."""
    ondemand = costs.ondemand_cost(per_call) * len(records)
    batch = costs.batch_cost(per_call) * len(records)
    return {"records": len(records), "ondemand_cost": round(ondemand, 2),
            "batch_cost": round(batch, 2),
            "savings_pct": round((ondemand - batch) / ondemand * 100, 1) if ondemand else 0.0}
