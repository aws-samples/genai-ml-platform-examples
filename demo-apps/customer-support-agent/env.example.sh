# AWS-mode configuration for the AIM363 demo.
#
#   cp env.example.sh env.local.sh    # env.local.sh is gitignored
#   # edit if needed (the defaults below are already the live values)
#   source env.local.sh
#
# ---------------------------------------------------------------------------
# WHAT THIS FILE IS FOR -- AND WHAT IT IS NOT
#
# This is for running the notebook `.py` sources AS SCRIPTS FROM A SHELL, which is useful
# for the read-only / inference-only paths (e.g. nbsrc/05_aws_consumers_and_drift.py).
#
# It is NOT part of the SMUS flow. Inside SMUS you run the notebooks as notebooks; each one
# self-configures in its first cell and needs no shell exports. See RUNBOOK.md.
#
# Do NOT use this to run 04 or 99 from a shell. Those mutate a real SMUS domain and require
# the SMUS PROJECT ROLE: creating assets / a data product / subscriptions needs DataZone
# project MEMBERSHIP, which is separate from IAM. Admin credentials validate code shape but
# are not a project member, so CreateAsset fails for a reason unrelated to the demo. Run
# them inside SMUS JupyterLab, in the project.
# ---------------------------------------------------------------------------
#
# reinvent_demo.config already DEFAULTS to the verified coordinates of the live SMUS domain
# (discovered read-only), so in that domain you only need DEMO_MODE=aws. These exports make
# the choice explicit and let you point at a different domain.
#
# NOTE: config snapshots these into dataclasses at IMPORT time. Export before the Python
# process starts; setting them after `import reinvent_demo.config` is a silent no-op.

export DEMO_MODE=aws
export AWS_REGION=us-west-2
export DEMO_AWS_PROFILE=                 # a notebook kernel does NOT inherit an exported AWS_PROFILE

# REQUIRED. From your SageMaker Unified Studio URL. There is no default.
export DEMO_DOMAIN_ID=
# REQUIRED. The project inside that domain.
export DEMO_PROJECT_ID=
# REQUIRED. The domain's resources bucket, named ...-<your-account-id>.
export DEMO_BUCKET=
export DEMO_PREFIX=aim363-demo

# Inference (Nova on inference profiles is what this account has enabled).
export DEMO_BEDROCK_MODEL_ID=us.amazon.nova-lite-v1:0
export DEMO_DISTILL_MODEL_ID=us.amazon.nova-micro-v1:0

# Keep the live Bedrock evaluation small (real calls cost money + time).
export DEMO_AWS_EVAL_SAMPLE=40

# Cost guards -- expensive operations only run when these are set (notebook 06).
# export DEMO_RUN_BATCH=1                 # submit a real Bedrock batch job (needs the role below)
# export DEMO_BATCH_ROLE_ARN=arn:aws:iam::123456789012:role/<bedrock-batch-service-role>
# export DEMO_LAUNCH_TRAINING=1          # launch a real SageMaker fine-tune / Bedrock distillation (GPU $$)
# export DEMO_SM_EXEC_ROLE=arn:aws:iam::123456789012:role/service-role/<SageMaker-ExecutionRole>
#   ^ DEMO_SMAI_EXECUTION_ROLE_ARN is accepted as a fallback if DEMO_SM_EXEC_ROLE is unset.

# The role BEDROCK assumes to read S3 for the managed knowledge base (notebook 05, chat).
# Needed for a LOCAL run: inside SMUS the project role is auto-detected, but resolving it
# requires DataZone project membership that a local session usually does not have.
# This is NOT the SageMaker execution role above: its trust policy must name
# bedrock.amazonaws.com (SageMaker's names sagemaker.amazonaws.com). See RUNBOOK.md
# "Knowledge base role" for the trust policy and permissions.
# export DEMO_KB_ROLE_ARN=arn:aws:iam::123456789012:role/<bedrock-kb-service-role>

# Overriding a deterministic input (seed, sizing, cost coefficients) makes local_checks.py
# SKIP its scoreboard assertions with a printed reason, rather than reporting a regression.
# export DEMO_SEED=20261203
