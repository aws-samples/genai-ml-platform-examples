"""Live model customization -- the §4 fine-tune and distillation levers.

Two customization paths, both behind cost guards and both fed by the GOVERNED join
(transcript + structured features + targets), which is the point: customization is only
safe when there is one versioned source and a governed eval set to prove the result.

    fine-tune (SageMaker JumpStart)   real .fit() behind DEMO_LAUNCH_TRAINING
    distillation (Bedrock)            create_model_customization_job(DISTILLATION)
                                      behind DEMO_LAUNCH_TRAINING

With the guard off, each function returns a PLAN: the dataset it built, where it is in
S3, and the exact job it would launch -- no GPU time, no spend. The SageMaker SDK is
imported lazily inside the launch branch, so the plan path works even where the SDK is
not installed (e.g. this repo's venv); inside SMUS the SDK is present.
"""

from __future__ import annotations

import json
import random

from . import config, consumers, source

# The strict-JSON triage contract, reused from the served model.
from .consumers import TRIAGE_SYSTEM


def build_finetune_pairs(src: source.Source, limit: int | None = None) -> list[dict]:
    """(prompt, completion) pairs = the governed join across both halves of the product.

    prompt      <- transcript + customer features + policy index   (unstructured + structured)
    completion  <- queue, priority, policy_citation                (structured targets)

    One example cannot be built without BOTH the descriptions/tickets AND the labels --
    the join is why the data must be one governed product, not three copies.
    """
    pidx = source.policy_index(src)
    products = {p["product_id"]: p for p in src.products}
    pairs = []
    for t in src.tickets:
        g = src.gold[t["ticket_id"]]
        prod = products.get(t["product_id"], {})
        prompt = (f"{TRIAGE_SYSTEM}\n\nPOLICY INDEX\n{pidx}\n\n"
                  f"PRODUCT\n{prod.get('description','')}\n\n"
                  f"CUSTOMER CONTEXT\ncustomer_tier={t['customer_tier']}; "
                  f"repeat_contact_count={t['repeat_contact_count']}\n\n"
                  f"TICKET\n{t['transcript']}\n\nTRIAGE JSON:")
        completion = json.dumps({"queue": g["queue"], "priority": g["priority"],
                                 "policy_citation": g["policy_citation"]}, separators=(",", ":"))
        pairs.append({"prompt": prompt, "completion": completion})
        if limit and len(pairs) >= limit:
            break
    return pairs


def write_dataset(pairs: list[dict], val_fraction: float = 0.15) -> dict:
    rng = random.Random(config.SIZING.seed)
    shuffled = pairs[:]
    rng.shuffle(shuffled)
    cut = int(len(shuffled) * (1 - val_fraction))
    out = config.ARTIFACT_DIR / "finetune"
    out.mkdir(parents=True, exist_ok=True)
    paths = {}
    for name, rows in (("train", shuffled[:cut]), ("validation", shuffled[cut:])):
        p = out / f"{name}.jsonl"
        p.write_text("\n".join(json.dumps(r) for r in rows))
        paths[name] = str(p)
    (out / "template.json").write_text(json.dumps({"prompt": "{prompt}", "completion": "{completion}"}))
    return {"dir": str(out), "paths": paths, "train_rows": cut, "val_rows": len(shuffled) - cut}


def _derive_max_input_length(pairs: list[dict], floor: int = 256,
                             ceiling: int = 4096) -> int:
    """Smallest power-of-two sequence length that fits every example, with headroom.

    The trainer pads EVERY example to max_input_length, so this value sets the per-step
    cost directly. A constant larger than the data is pure waste: the demo's examples top
    out around 380 tokens, so the old hard-coded 2048 bought a 5.5x padding multiple and
    nothing else -- 36 s/step on 4x T4 where single digits would do.

    Deriving it also means the value cannot silently go wrong when the data changes, which
    a constant would. Truncation is the failure to avoid, so:
      * length is estimated with consumers.est_tokens (chars/4), which is approximate, so
        a 1.5x safety factor covers a real tokenizer splitting more aggressively;
      * the result is rounded UP to a power of two, which is what these trainers prefer;
      * `floor` keeps tiny datasets from picking a degenerate length.
    """
    if not pairs:
        return floor
    longest = max(consumers.est_tokens(p["prompt"]) + consumers.est_tokens(p["completion"])
                  for p in pairs)
    needed = int(longest * 1.5)
    size = floor
    while size < needed and size < ceiling:
        size *= 2
    return min(size, ceiling)


def _upload_dataset(dataset_dir: str) -> str:
    import pathlib

    s3 = config.aws_client("s3")
    cfg = config.AWS
    key_prefix = f"{cfg.prefix}/finetune-dataset"
    for p in pathlib.Path(dataset_dir).glob("*"):
        s3.upload_file(str(p), cfg.bucket, f"{key_prefix}/{p.name}")
    return f"s3://{cfg.bucket}/{key_prefix}/"


def launch_finetune(src: source.Source) -> dict:
    """Build + (guarded) launch a SageMaker JumpStart instruction fine-tune of the triage
    model on the governed join."""
    cfg = config.AWS
    pairs = build_finetune_pairs(src)
    ds = write_dataset(pairs)
    plan = {
        "lever": "fine-tune (SageMaker JumpStart)",
        "base_model": cfg.base_model,
        "base_model_version": cfg.base_model_version,
        "instance_type": cfg.training_instance,
        "dataset": ds,
        "role_arn": cfg.sm_execution_role_arn or "<DEMO_SM_EXEC_ROLE unset>",
        "guard": {"DEMO_LAUNCH_TRAINING": cfg.launch_training},
        "launched": False,
    }
    if not cfg.launch_training:
        plan["reason_not_launched"] = "DEMO_LAUNCH_TRAINING is not set (cost guard)"
        return plan
    if not cfg.sm_execution_role_arn:
        plan["reason_not_launched"] = "DEMO_SM_EXEC_ROLE is not set"
        return plan

    # Check the SDK BEFORE uploading. The import below needs the v2 `sagemaker.jumpstart`
    # namespace, which SDK v3 removed, and an unpinned `pip install sagemaker` now resolves
    # to v3. Checked after the upload, a v3 kernel wrote the whole dataset to S3 and then
    # died on ModuleNotFoundError -- an S3 write with nothing to show for it, and an error
    # that reads as a missing package rather than a wrong major version.
    try:
        import importlib.metadata as _md
        _sm_version = _md.version("sagemaker")
    except Exception:  # noqa: BLE001  version is for the message only
        _sm_version = ""
    try:
        from sagemaker.jumpstart.estimator import JumpStartEstimator  # lazy
    except ImportError as exc:
        plan["reason_not_launched"] = (
            f"sagemaker.jumpstart is unavailable ({exc})"
            + (f"; sagemaker {_sm_version} is installed and SDK v3 removed that namespace"
               if _sm_version and not _sm_version.startswith("2.") else "")
            + ". Fix: %pip install -q 'sagemaker>=2.198,<3' then restart the kernel. "
              "Nothing was uploaded or launched.")
        return plan

    # Build the estimator BEFORE uploading: this is where JumpStart resolves the model
    # specs and refuses a vulnerable training script, and there is no reason to write a
    # dataset to S3 for a job that cannot start.
    try:
        import sagemaker

        # Pin the SageMaker session to THIS demo's session, exactly as
        # apps.setup_triage_endpoint does for the deploy. Without it JumpStartEstimator
        # builds its own default boto3 session, which ignores DEMO_AWS_PROFILE and so
        # resolves a different account and region than the role and bucket belong to. Two
        # failures follow, and neither names the cause:
        #   * CreateTrainingJob -> "RoleArn: Cross-account pass role is not allowed",
        #     because the caller is in the ambient account and the role is in the demo's;
        #   * the training image resolves from the AMBIENT region (an us-east-1 image URI
        #     for a us-west-2 run), so the job pulls from the wrong regional cache.
        # Keep EVERY write inside the demo's own bucket and prefix. By default the SDK
        # writes model artifacts, the uploaded source and the profiler stream to its own
        # `sagemaker-<region>-<account>` bucket, which the SMUS project role has no
        # policy for. The job then trains successfully and dies at the upload:
        #   AccessDenied: s3:PutObject on
        #   arn:aws:s3:::sagemaker-us-west-2-<acct>/<job>/profiler-output/...
        # Granting the role a second bucket would be the wrong fix; the demo already owns
        # a prefix it can write to. default_bucket_prefix matters as much as
        # default_bucket, because the role's policy is scoped to the prefix, not the
        # whole bucket.
        sm_session = sagemaker.Session(
            boto_session=config.aws_session(),
            default_bucket=cfg.bucket,
            default_bucket_prefix=cfg.prefix,
        )
        out_base = f"s3://{cfg.bucket}/{cfg.prefix}/finetune"

        est = JumpStartEstimator(
            model_id=cfg.base_model, model_version=cfg.base_model_version,
            instance_type=cfg.training_instance,
            environment={"accept_eula": "true"}, role=cfg.sm_execution_role_arn,
            tolerate_vulnerable_model=cfg.tolerate_vulnerable_model,
            region=cfg.region, sagemaker_session=sm_session,
            output_path=f"{out_base}/output/",
            code_location=f"{out_base}/code/",
            # The profiler stream is the write that actually failed, and it is of no use
            # to this demo: it samples system metrics for performance tuning, not anything
            # the scoreboard reports. Off means one less thing needing write access.
            disable_profiler=True,
        )
    except Exception as exc:  # noqa: BLE001  reason as data, like every other gate here
        name = type(exc).__name__
        if "Vulnerable" in name:
            plan["reason_not_launched"] = (
                f"{cfg.base_model} has known-vulnerable dependencies in its TRAINING "
                f"script, so the SageMaker SDK refuses to train it ({name}). Every "
                f"published version of the Llama-3 family carries the same ones, so "
                f"pinning a newer DEMO_BASE_MODEL_VERSION does not help. Either switch "
                f"DEMO_BASE_MODEL to a model whose training script is clean "
                f"(huggingface-textgeneration1-gpt-neo-125m is the cheapest, and takes "
                f"the same hyperparameters), or set DEMO_TOLERATE_VULNERABLE_MODEL=1 to "
                f"waive the check deliberately. Nothing was uploaded or launched.")
        else:
            plan["reason_not_launched"] = (
                f"could not build the JumpStart estimator: {name}: {exc}"
                f". Nothing was uploaded or launched.")[:600]
        plan["vulnerability_waived"] = cfg.tolerate_vulnerable_model
        return plan

    # Resolve the hyperparameters against THIS model's own set, still before uploading.
    #
    # write_dataset() emits {"prompt", "completion"} rows plus a template.json, which is
    # JumpStart's INSTRUCTION format, so instruction_tuned must be True. But the set a
    # model accepts varies, and hard-coding three names broke on the chat variants:
    # meta-textgeneration-llama-2-7b-f defaults chat_dataset='True', and its training
    # script rejects both at once --
    #     ValueError: At most one of the parameter instruction_tuned and chat_dataset can
    #     be True. Both are specified to be True.
    # which surfaced only inside the container, after the GPU was already running. The
    # plain llama-2-7b defaults it to 'False', and gpt-neo has no such hyperparameter at
    # all, so this cannot be a constant.
    try:
        from sagemaker import hyperparameters as _sm_hp

        defaults = _sm_hp.retrieve_default(
            model_id=cfg.base_model, model_version=cfg.base_model_version,
            region=cfg.region)
    except Exception as exc:  # noqa: BLE001  reason as data; do NOT launch on a guess
        plan["reason_not_launched"] = (
            f"could not read the model's default hyperparameters "
            f"({type(exc).__name__}: {exc}), so the instruction/chat dataset conflict "
            f"cannot be resolved safely. Nothing was uploaded or launched.")[:600]
        return plan

    seq_len = cfg.train_max_input_length or _derive_max_input_length(pairs)
    wanted = {"instruction_tuned": "True", "epoch": "1",
              "max_input_length": str(seq_len)}
    if cfg.train_max_samples:
        wanted["max_train_samples"] = str(cfg.train_max_samples)
    if "chat_dataset" in defaults:
        # Our data is instruction-formatted, so turn the chat path off explicitly rather
        # than inheriting a True default from a chat-tuned model.
        wanted["chat_dataset"] = "False"
    hyperparameters = {k: v for k, v in wanted.items() if k in defaults}

    train_uri = _upload_dataset(ds["dir"])
    plan["train_uri"] = train_uri
    # Record the waiver on the plan when one was used, so an artifact or a slide built from
    # this never shows a training run without showing that the check was overridden.
    plan["vulnerability_waived"] = cfg.tolerate_vulnerable_model
    plan["hyperparameters"] = hyperparameters

    est.set_hyperparameters(**hyperparameters)
    est.fit({"training": train_uri}, logs="None", wait=True)
    plan["launched"] = True
    plan["job_name"] = est.latest_training_job.name
    plan["model_data"] = est.model_data
    return plan


def launch_distillation(src: source.Source, teacher: str | None = None,
                        student: str | None = None) -> dict:
    """Build + (guarded) launch a Bedrock Model Distillation job.

    Distillation fits the §4 "high-volume look-alike" workload: a cheaper student model
    trained from a stronger teacher's responses on the governed prompts. Guarded by
    DEMO_LAUNCH_TRAINING. Returns a plan otherwise.
    """
    cfg = config.AWS
    # The distillation teacher is NOT bedrock_model_id. That one serves chat/refund/triage
    # (Nova Lite), and Nova is not a valid distillation pair in this region -- passing it
    # produced only "The provided model identifier is invalid".
    teacher = teacher or cfg.distill_teacher_model_id
    student = student or cfg.distill_model_id
    pairs = build_finetune_pairs(src, limit=1000)
    # distillation input is a prompts file; the teacher supplies the completions
    prompts = [{"schemaVersion": "bedrock-conversation-2024",
                "messages": [{"role": "user", "content": [{"text": p["prompt"]}]}]}
               for p in pairs]
    plan = {
        "lever": "distillation (Bedrock)",
        "teacher_model": teacher,
        "student_model": student,
        "prompt_records": len(prompts),
        "role_arn": cfg.sm_execution_role_arn or "<training role unset>",
        "guard": {"DEMO_LAUNCH_TRAINING": cfg.launch_training},
        "launched": False,
    }
    if not cfg.launch_training:
        plan["reason_not_launched"] = "DEMO_LAUNCH_TRAINING is not set (cost guard)"
        return plan
    if not cfg.sm_execution_role_arn:
        plan["reason_not_launched"] = "no training/customization role set"
        return plan

    # Check the student is a valid distillation target BEFORE writing prompts to S3 and
    # submitting. CreateModelCustomizationJob's only complaint is "The provided model
    # identifier is invalid", which names neither which identifier nor why, and the
    # answer is region-specific: the Nova pairs exist in us-east-1, the Llama pairs in
    # us-west-2. Listing the real targets turns that into something actionable.
    try:
        br_check = config.aws_client("bedrock")
        targets = [m["modelId"] for m in br_check.list_foundation_models(
            byCustomizationType="DISTILLATION").get("modelSummaries", [])]
    except Exception as exc:  # noqa: BLE001  reason as data; absence is not a verdict
        targets = []
        plan["distillation_targets_note"] = f"{type(exc).__name__}: {exc}"[:160]

    if targets and student not in targets:
        plan["reason_not_launched"] = (
            f"student {student!r} is not a distillation target in {cfg.region}. "
            f"Valid here: {', '.join(targets)}. Note Nova supports distillation only in "
            f"us-east-1, and an identifier with a 'us.' prefix is an inference profile "
            f"rather than a base model, which also fails. Set DEMO_DISTILL_MODEL_ID. "
            f"Nothing was uploaded or submitted.")[:600]
        plan["valid_students"] = targets
        return plan

    s3 = config.aws_client("s3")
    in_key = f"{cfg.prefix}/distill/prompts.jsonl"
    out_prefix = f"{cfg.prefix}/distill/output/"
    s3.put_object(Bucket=cfg.bucket, Key=in_key,
                  Body="\n".join(json.dumps(p) for p in prompts).encode())
    br = config.aws_client("bedrock")
    import time
    job = f"aim363-distill-{int(time.time())}"
    resp = br.create_model_customization_job(
        jobName=job,
        customModelName=f"aim363-triage-student-{int(time.time())}",
        roleArn=cfg.sm_execution_role_arn,
        customizationType="DISTILLATION",
        baseModelIdentifier=student,
        trainingDataConfig={"s3Uri": f"s3://{cfg.bucket}/{in_key}"},
        outputDataConfig={"s3Uri": f"s3://{cfg.bucket}/{out_prefix}"},
        customizationConfig={"distillationConfig": {
            "teacherModelConfig": {"teacherModelIdentifier": teacher, "maxResponseLengthForInference": 256}}},
    )
    plan["launched"] = True
    plan["job_arn"] = resp.get("jobArn")
    return plan
