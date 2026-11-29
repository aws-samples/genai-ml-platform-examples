"""Central configuration for the AIM363 running-example demo.

Environment-overridable so the same notebooks run in two places:

  DEMO_MODE=local  (default)  no AWS calls; a JSON-backed fake catalog and a
                              rule-based stand-in for each model. This is the mode
                              you test in Kiro and rehearse with.
  DEMO_MODE=aws               real boto3 against SageMaker Catalog / Bedrock /
                              SageMaker AI. (Phase 2 wiring; local is the default so
                              an accidental run never touches an account.)

Nothing here touches the network at import time.
"""

from __future__ import annotations

import os
import pathlib
import re
from dataclasses import dataclass, field

# --------------------------------------------------------------------------
# Mode
# --------------------------------------------------------------------------

MODE = os.environ.get("DEMO_MODE", "local").strip().lower()
if MODE not in ("local", "aws"):
    raise ValueError(f"DEMO_MODE must be 'local' or 'aws', got {MODE!r}")

IS_LOCAL = MODE == "local"
IS_AWS = MODE == "aws"


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _int(name: str, default: int) -> int:
    try:
        return int(_env(name) or default)
    except ValueError:
        return default


def _slug(raw: str) -> str:
    """Normalise a namespace to what Glue accepts in a table name.

    Glue table names are lowercase alphanumerics and underscores; anything else is
    rejected, and the rejection lands AFTER upload_version() has already written the
    parquet. So this is strict on purpose rather than forgiving at the API boundary.
    """
    s = re.sub(r"[^a-z0-9_]+", "_", raw.strip().lower()).strip("_")
    return s[:24]


# --------------------------------------------------------------------------
# Paths
# --------------------------------------------------------------------------


def _find_root() -> pathlib.Path:
    return pathlib.Path(__file__).resolve().parent.parent  # .../demo


ROOT = _find_root()
STATE_DIR = pathlib.Path(_env("DEMO_STATE_DIR") or (ROOT / ".demo_state"))
DATA_DIR = STATE_DIR / "data"          # the single source of truth (Phase 2)
COPIES_DIR = STATE_DIR / "copies"      # the three private copies (Phase 1)
EVIDENCE_DIR = STATE_DIR / "evidence"
ARTIFACT_DIR = STATE_DIR / "artifacts"

for _d in (STATE_DIR, DATA_DIR, COPIES_DIR, EVIDENCE_DIR, ARTIFACT_DIR):
    try:
        _d.mkdir(parents=True, exist_ok=True)
    except OSError as _exc:
        # Importing this module writes to disk, which fails anywhere the filesystem is
        # read-only. In the AgentCore runtime the code lands in /var/task, so the import
        # died with a bare
        #     PermissionError: [Errno 13] Permission denied: '/var/task/.demo_state'
        # the agent never bound its port, and the only thing AgentCore could report was
        # "Runtime initialization time exceeded" -- a message that describes the symptom
        # and hides the cause. It cost several deploy cycles to find in CloudWatch.
        #
        # Re-raised rather than tolerated, because the rest of the package assumes these
        # directories exist and a silent fallback would move the failure somewhere less
        # obvious. What is added is the remedy, in the same spirit as source.write()
        # naming its missing dependency.
        raise OSError(
            f"cannot create the demo state directory {_d}: {_exc}. Importing "
            f"reinvent_demo.config creates {STATE_DIR} and four subdirectories, so the "
            f"location must be writable. On a read-only filesystem (an AgentCore runtime, "
            f"a Lambda package, a container with a read-only root) set DEMO_STATE_DIR to a "
            f"writable path such as /tmp/aim363-state before importing this package."
        ) from _exc


# --------------------------------------------------------------------------
# Scenario constants (the names the deck and the script refer to)
# --------------------------------------------------------------------------

COMPANY = "AnyCompany"

# --------------------------------------------------------------------------
# Namespace -- run 04/05/06 against a shared SMUS domain without touching
# anything an earlier run published.
#
# Notebook 04 mutates two classes of object BY NAME, independent of the S3 prefix:
# aws.dedupe_listings() deletes every asset carrying a published asset's name except
# the one it just created, and ensure_glue_table() falls back to update_table() on
# conflict, rewriting that table's LOCATION. Both succeed silently against someone
# else's objects when the names collide. DEMO_NAMESPACE moves every name and prefix
# the notebooks create, so there is nothing to collide with.
#
# Empty (the default) reproduces the original shared names exactly -- the committed
# demo keeps publishing aim363_product_descriptions to the same prefix it always has.
NAMESPACE = _slug(_env("DEMO_NAMESPACE"))

# Prefix on the Glue table + DataZone asset names. The notebooks and local_checks
# derive every name from this, so it is the only place the string lives.
ASSET_PREFIX = _env("DEMO_ASSET_PREFIX") or (f"aim363_{NAMESPACE}_" if NAMESPACE else "aim363_")


def _ns_suffix(sep: str = "-") -> str:
    """`-ravi` when namespaced, `` otherwise -- for names Glue does not constrain."""
    return f"{sep}{NAMESPACE}" if NAMESPACE else ""


def asset_name(bare: str) -> str:
    """Catalog name for one of the five assets, e.g. `product_descriptions`."""
    return f"{ASSET_PREFIX}{bare}"


def bare_name(asset: str) -> str:
    """Inverse of asset_name(): strip the catalog prefix back to the dataset name.

    The on-disk and S3 layout is keyed by the BARE name (source.table_dir), so this is
    what keeps the catalog's LOCATION and the parquet writer agreeing by construction.
    """
    return asset.removeprefix(ASSET_PREFIX)


def state_path(filename: str) -> pathlib.Path:
    """STATE_DIR path for a per-run RECEIPT, carrying the namespace.

    `aws_publish.json` becomes `aws_publish_rv.json` under DEMO_NAMESPACE=rv, and is
    unchanged when the namespace is empty.

    Use this for anything that records WHAT A RUN CREATED in AWS. Notebook 99 deletes by
    recorded id, so two namespaced runs sharing one receipt file means the second
    overwrites the first and the first run's resources are orphaned with nothing pointing
    at their ids. That is a leak of billable resources, not a cosmetic collision.

    NOT for output artefacts like `scoreboard.md`: overwriting one loses a rendering, not a
    resource, and it is also written by the local-mode notebooks 00 and 03 where a
    namespace has no meaning.
    """
    p = pathlib.Path(filename)
    return STATE_DIR / f"{p.stem}{_ns_suffix('_')}{p.suffix}"


def publish_state_path() -> pathlib.Path:
    """Where notebook 04 records the catalog objects it created, for 99 to delete."""
    return state_path("aws_publish.json")


def apps_state_path() -> pathlib.Path:
    """Where notebook 05 records the billable backends it created, for 99 to delete.

    The knowledge base, the triage endpoint and the orchestrator runtime all land here.
    Namespaced for the same reason as the publish receipt, and more urgently: a GPU
    endpoint and an AgentCore runtime bill until torn down, so an orphaned receipt costs
    money rather than just leaving catalog clutter.
    """
    return state_path("aws_apps.json")


# The three applications, and the data each one consumes from the shared source.
CONSUMERS = {
    "chat": {
        "name": "Customer chat assistant",
        "pattern": "RAG",
        "reads": ["product_descriptions", "return_policies"],
        "serving": "real-time inference",
    },
    "triage": {
        "name": "Ticket triage model",
        "pattern": "real-time endpoint",
        "reads": ["support_tickets", "product_descriptions", "return_policies"],
        "serving": "SageMaker JumpStart endpoint (Qwen)",
    },
    "refund": {
        "name": "Refund agent",
        "pattern": "tool use",
        "reads": ["product_descriptions", "return_policies", "customer_profiles"],
        "serving": "agent (AgentCore)",
    },
}

# The routing queues a ticket can land in, and the policy family that governs each.
QUEUES = [
    "returns_specialist",
    "billing_tier2",
    "tech_support_tier1",
    "shipping_claims",
    "general_inquiry",
]
PRIORITIES = ["P1", "P2", "P3", "P4"]

# A product's RETURN CLASS is the routing-relevant attribute that lives IN the
# description. This is the hinge of the whole demo: when marketing rewrites a
# description and changes the class, the correct triage queue / refund decision for
# that product changes with it. A model trained on the old text keeps the old class.
RETURN_CLASSES = ["standard_30d", "final_sale", "hazmat_no_ship", "warranty_only"]

# The ONE class a refund is approved for. Named because the literal was repeated in six
# places: both refund prompts, both verdict comparisons, the gold computation, and the
# chat verdict. A printed explanation of the rule has to be the same rule the code
# applies, and with six copies there was nothing holding them together.
REFUNDABLE_CLASS = "standard_30d"

# Interactions per day, straight from the abstract. Used for cost projections.
DAILY_INTERACTIONS = _int("DEMO_DAILY_INTERACTIONS", 10_000)

# How many product descriptions marketing rewrites in the drift event.
DESCRIPTIONS_REWRITTEN = _int("DEMO_DESCRIPTIONS_REWRITTEN", 500)


# --------------------------------------------------------------------------
# Versioning -- the artefacts that must move together
# --------------------------------------------------------------------------

# v1 is what every consumer was built on. v2 is after the marketing rewrite.
DATA_VERSION_BEFORE = "v1"
DATA_VERSION_AFTER = "v2"

DATA_PRODUCT_NAME = _env("DEMO_DATA_PRODUCT_NAME") or (
    f"AnyCompany Support Data Product{_ns_suffix(' - ')}"
)


# --------------------------------------------------------------------------
# Sizing (small on purpose -- the numbers are evidence, not a benchmark)
# --------------------------------------------------------------------------


@dataclass
class Sizing:
    n_products: int = field(default_factory=lambda: _int("DEMO_N_PRODUCTS", 1200))
    n_policies: int = field(default_factory=lambda: _int("DEMO_N_POLICIES", 12))
    n_tickets: int = field(default_factory=lambda: _int("DEMO_N_TICKETS", 3000))
    n_customers: int = field(default_factory=lambda: _int("DEMO_N_CUSTOMERS", 800))
    seed: int = field(default_factory=lambda: _int("DEMO_SEED", 20261203))
    # Evaluation subset size for the (stubbed) model scoring.
    eval_sample: int = field(default_factory=lambda: _int("DEMO_EVAL_SAMPLE", 600))


SIZING = Sizing()


# --------------------------------------------------------------------------
# Cost model (Phase 2 cost levers). Illustrative unit economics, overridable.
# These are NOT live prices; they are round numbers that make the levers legible.
# --------------------------------------------------------------------------


@dataclass
class CostModel:
    # $ per 1K tokens, on-demand real-time inference.
    input_per_1k: float = field(default_factory=lambda: float(_env("DEMO_COST_INPUT_1K", "0.003")))
    output_per_1k: float = field(default_factory=lambda: float(_env("DEMO_COST_OUTPUT_1K", "0.015")))
    # Prompt caching: writing a cache entry costs a premium once; cached reads are cheap.
    cache_write_multiplier: float = field(default_factory=lambda: float(_env("DEMO_CACHE_WRITE_MULT", "1.25")))
    cache_read_multiplier: float = field(default_factory=lambda: float(_env("DEMO_CACHE_READ_MULT", "0.10")))
    # Batch inference discount vs on-demand.
    batch_multiplier: float = field(default_factory=lambda: float(_env("DEMO_BATCH_MULT", "0.50")))
    # Note: the fine-tune's sequence length and row cap are AwsConfig concerns, not cost
    # coefficients; see train_max_input_length / train_max_samples below.
    # Distillation: a smaller student model's per-token cost relative to the teacher.
    distilled_cost_ratio: float = field(default_factory=lambda: float(_env("DEMO_DISTILL_RATIO", "0.20")))


COST = CostModel()


# Minimum prompt-prefix tokens a Bedrock cache checkpoint needs, by model-id substring.
# Source: Bedrock User Guide, "Prompt caching" -> "Supported models, Regions, and explicit
# caching limits". Keyed on a substring so the cross-Region inference-profile prefixes
# (`us.amazon.nova-lite-v1:0`) match the same entry as the bare model id.
#
# These are SERVICE limits, not the demo's cost coefficients, which is why they sit beside
# CostModel rather than inside it: nothing here is tunable by env, and getting one wrong
# changes what the service does rather than what the slide claims.
#
# This exists because a prefix below the minimum fails silently in the most confusing way
# available: the call succeeds, the response reports cacheWriteInputTokens, and
# cacheReadInputTokens is 0 forever. The docs are explicit -- "if you add a cache
# checkpoint before the total prompt prefix meets the minimum number of tokens, your
# inference still succeeds, but your prefix isn't cached" -- so a too-short prefix is
# indistinguishable from caching being broken unless something checks the threshold.
CACHE_MIN_PREFIX_TOKENS = {
    "amazon.nova": 1024,       # 1K per the limits table (Nova Lite / Micro / Pro)
    "anthropic.claude": 512,   # 512 for the current Claude line
}
# Used when the model is not in the table: the larger of the known minimums, so an unknown
# model is reported as ineligible rather than silently assumed to be cacheable.
CACHE_MIN_PREFIX_TOKENS_DEFAULT = 1024


def cache_min_prefix_tokens(model_id: str | None = None) -> int:
    """Minimum cacheable prefix length for `model_id` (default: the configured model)."""
    mid = (model_id or AWS.bedrock_model_id or "").lower()
    for key, minimum in CACHE_MIN_PREFIX_TOKENS.items():
        if key in mid:
            return minimum
    return CACHE_MIN_PREFIX_TOKENS_DEFAULT


# --------------------------------------------------------------------------
# AWS wiring (only read in DEMO_MODE=aws; Phase 2)
#
# This demo is built ENTIRELY IN SMUS (SageMaker Unified Studio): the governed data
# product and all three consumers live in one SMUS project/domain. Unlike the interop
# demo, there is no cross-studio boundary in the story -- SMAI Studio is a fallback
# only. So the AWS wiring is a single SMUS domain + project, Bedrock for managed
# inference, and SageMaker AI (reached from the same project) for training/distillation.
# --------------------------------------------------------------------------


# The SMUS domain, project and bucket are NOT defaulted. They identify someone's
# account, and this repo is published for other people to run in their own.
#
# They used to carry the author's values as defaults, which meant a reader who skipped
# the setup got an AccessDenied naming a domain they had never heard of, and every clone
# shipped those identifiers. `AWS_SETTINGS` below names them, `missing()` reports which
# are unset, and `require_aws_settings()` turns that into one sentence a reader can act
# on. Local mode needs none of this, so nothing raises at import: notebooks 00 to 03 run
# with no AWS configuration at all, which is the on-ramp.
AWS_SETTINGS: tuple[tuple[str, str, str], ...] = (
    ("domain_id", "DEMO_DOMAIN_ID", "the SageMaker Unified Studio domain id, like dzd-..."),
    ("project_id", "DEMO_PROJECT_ID", "the project id inside that domain"),
    ("bucket", "DEMO_BUCKET", "the domain's S3 bucket, usually "
                              "<domain-resources-bucket>-<account-id>"),
)


@dataclass
class AwsConfig:
    region: str = field(default_factory=lambda: _env("AWS_REGION", "us-west-2"))
    profile: str = field(default_factory=lambda: _env("DEMO_AWS_PROFILE") or _env("AWS_PROFILE"))
    # The single SMUS domain + project everything is built in. No defaults: see above.
    domain_id: str = field(default_factory=lambda: _env("DEMO_DOMAIN_ID"))
    project_id: str = field(default_factory=lambda: _env("DEMO_PROJECT_ID"))
    bucket: str = field(default_factory=lambda: _env("DEMO_BUCKET"))
    # Where the demo data lives in S3. To make S3 Object Collection assets show as
    # MANAGED (and grant real S3 access on subscription), the data must sit UNDER the
    # project's S3 connection location -- s3://<bucket>/<domain>/<project>/dev/... --
    # which is registered with S3 Access Grants. A prefix outside that location resolves
    # no connectionId and the collection publishes as unmanaged. Default is derived from
    # domain_id/project_id below; override wholesale with DEMO_PREFIX if needed.
    prefix: str = field(default_factory=lambda: _env("DEMO_PREFIX", ""))

    def __post_init__(self):
        # Derived only when both parts are known. With the domain and project unset this
        # used to build "//dev/aim363-demo", a prefix that is syntactically fine and
        # points nowhere, so an unconfigured run would have written to a path that looked
        # deliberate. Empty is the honest value, and `require_aws_settings` is what turns
        # it into a message.
        if not self.prefix and self.domain_id and self.project_id:
            # DEMO_NAMESPACE goes in the LAST segment, never above dev/. The S3
            # collections publish as MANAGED only when the data sits under the
            # project's own connection location (domain/project/dev/...); a namespace
            # inserted higher resolves no connectionId, so the assets publish
            # unmanaged and a subscription grants no S3 access.
            self.prefix = f"{self.domain_id}/{self.project_id}/dev/aim363-demo{_ns_suffix()}"
    # Managed inference for chat + refund + triage; Nova on inference profiles is what
    # this account has enabled. Claude ids also work once enabled in Bedrock console.
    bedrock_model_id: str = field(
        default_factory=lambda: _env("DEMO_BEDROCK_MODEL_ID", "us.amazon.nova-lite-v1:0")
    )
    # SMAI Studio execution role -- only used if the fallback path is exercised.
    smai_execution_role_arn: str = field(default_factory=lambda: _env("DEMO_SMAI_EXECUTION_ROLE_ARN"))

    # Fine-tune base model (SageMaker JumpStart) + instance, for the customization cost
    # lever in notebook 06 (training.py). Not a consumer app: triage is served live from a
    # JumpStart Qwen endpoint (see qwen_* below), not a fine-tune.
    base_model: str = field(
        default_factory=lambda: _env("DEMO_BASE_MODEL", "meta-textgeneration-llama-3-2-1b-instruct")
    )
    # JumpStart model version. "*" takes the newest, which the SDK warns about because a
    # major-version bump can change the input/output signature; pin a version for a
    # repeatable demo.
    base_model_version: str = field(default_factory=lambda: _env("DEMO_BASE_MODEL_VERSION", "*"))
    # Opt in to training a JumpStart model whose TRAINING SCRIPT has known-vulnerable
    # pinned dependencies. OFF by default, deliberately: the SDK raises
    # VulnerableJumpStartModelError rather than silently training, and overriding that is a
    # security decision, not a configuration detail.
    #
    # It matters here because the whole Llama-3 family is flagged. Every one of the 95
    # published versions of meta-textgeneration-llama-3-2-1b-instruct (the default above)
    # carries the same three: black==23.7.0, brotli==1.0.9, transformers==4.43.1. So the
    # SDK's advice to "specify a more recent model version" cannot be followed, and the
    # real choice is a different base model or an explicit waiver.
    #
    # Base models whose training script is CLEAN, verified against the us-west-2 manifest,
    # all supporting the same hyperparameters this code sets:
    #   huggingface-textgeneration1-gpt-neo-125m   125M, cheapest, fits the default instance
    #   meta-textgeneration-llama-2-7b-f            7B, needs a larger instance
    #   huggingface-llm-falcon-7b-instruct-bf16     7B, needs a larger instance
    tolerate_vulnerable_model: bool = field(
        default_factory=lambda: _flag("DEMO_TOLERATE_VULNERABLE_MODEL", False)
    )
    training_instance: str = field(default_factory=lambda: _env("DEMO_TRAIN_INSTANCE", "ml.g5.2xlarge"))
    # Fine-tune sequence length. 0 (the default) means DERIVE IT FROM THE DATA, which is
    # the only sane default: the trainer pads every example to this length, so a constant
    # larger than the data costs exactly that multiple in GPU time. The demo's examples
    # top out near 380 tokens, and the previous hard-coded 2048 therefore spent about 5.5x
    # the compute it needed -- 36 s/step instead of single digits. Set a number to pin it.
    train_max_input_length: int = field(
        default_factory=lambda: _int("DEMO_TRAIN_MAX_INPUT_LEN", 0))
    # Cap the training rows. 0 = use the whole dataset. The fine-tune is a provenance
    # demonstration (nothing downstream consumes the model), so a few hundred rows proves
    # the governed join exactly as well as 2,550 and finishes in minutes.
    train_max_samples: int = field(default_factory=lambda: _int("DEMO_TRAIN_MAX_SAMPLES", 0))
    # Distillation student model on Bedrock (cheaper, for the high-volume workload).
    #
    # NOT a Nova model, and not an inference-profile id. Bedrock Model Distillation
    # supports a fixed table of teacher/student pairs, and it is region-specific:
    #   us-east-1  Nova Pro / Nova Premier -> Nova Lite, Nova Micro
    #   us-west-2  Llama 3.1 405B / 3.1 70B / 3.3 70B -> Llama 3.1 8B, 3.2 1B, 3.2 3B
    # This demo runs in us-west-2 (the SMUS domain and bucket are there), so the Nova
    # pairs are unavailable: every Nova model reports customizationsSupported=[] here, and
    # CreateModelCustomizationJob answers "The provided model identifier is invalid".
    # A "us." prefix is an inference profile rather than a base model, which fails the same
    # way, so both halves of the old default were wrong.
    #
    # The student id carries its context-window suffix (":128k"), which the customization
    # API requires and the inference APIs do not.
    distill_model_id: str = field(
        default_factory=lambda: _env("DEMO_DISTILL_MODEL_ID",
                                     "meta.llama3-1-8b-instruct-v1:0:128k")
    )
    # Distillation TEACHER. Separate from bedrock_model_id on purpose: that one serves
    # chat/refund/triage (Nova Lite) and is not a valid distillation teacher in this
    # region. Llama 3.1 70B supports both on-demand and inference-profile identifiers.
    distill_teacher_model_id: str = field(
        default_factory=lambda: _env("DEMO_DISTILL_TEACHER_MODEL_ID",
                                     "meta.llama3-1-70b-instruct-v1:0")
    )

    # Service roles for the live levers (only needed when the guard is on).
    #   batch  : a Bedrock batch service role (bedrock.amazonaws.com trust + S3 access)
    #   train  : a SageMaker execution role for JumpStart .fit() / distillation
    #   kb     : the service role Bedrock assumes to read S3 for the managed knowledge
    #            base. SEPARATE from the SageMaker execution role on purpose: Bedrock
    #            needs `bedrock.amazonaws.com` in the trust policy, SageMaker needs
    #            `sagemaker.amazonaws.com`, and the SMUS project role ships with only the
    #            latter. Passing the SageMaker resolver's answer here is what produced
    #            "The knowledge base role ... could not be assumed". Empty falls back to
    #            the SMUS project role (see resolve_kb_role).
    batch_role_arn: str = field(default_factory=lambda: _env("DEMO_BATCH_ROLE_ARN"))
    kb_role_arn: str = field(default_factory=lambda: _env("DEMO_KB_ROLE_ARN"))
    sm_execution_role_arn: str = field(
        default_factory=lambda: _env("DEMO_SM_EXEC_ROLE") or _env("DEMO_SMAI_EXECUTION_ROLE_ARN")
    )

    # Cost guards: the expensive operations only run when explicitly enabled.
    launch_training: bool = field(default_factory=lambda: _flag("DEMO_LAUNCH_TRAINING", False))
    run_batch: bool = field(default_factory=lambda: _flag("DEMO_RUN_BATCH", False))

    # Notebook 05 app cost guards + identifiers.
    #   build_kb       : Chat_App managed knowledge base create + ingest guard
    #   deploy_triage  : Triage_App JumpStart endpoint deploy guard
    #
    # NOTE: these default ON by explicit owner decision, unlike launch_training/run_batch
    # above (which stay OFF). This OVERRIDES the "cost guards default off" convention:
    # notebook 05 CREATES billable resources on a default run -- a managed knowledge base
    # and a ml.g5.2xlarge JumpStart endpoint that bills until torn down (run notebook 99
    # with DRY_RUN=False to delete it). Set DEMO_BUILD_KB=0 / DEMO_DEPLOY_TRIAGE=0 to fall
    # back to the plan-only + Converse path. Local mode still creates nothing: notebook 05
    # exits before any AWS call.
    build_kb: bool = field(default_factory=lambda: _flag("DEMO_BUILD_KB", True))
    deploy_triage: bool = field(default_factory=lambda: _flag("DEMO_DEPLOY_TRIAGE", True))
    # Triage model: the user-confirmed Qwen3 instruct model used text-only for ticket
    # classification, deployed via SageMaker JumpStart on a ml.g4dn.12xlarge (owner-selected
    # for endpoint usage; preflight checks the model's JumpStart supported-instance list,
    # and confirm endpoint quota before deploy).
    qwen_model_id: str = field(default_factory=lambda: _env("DEMO_QWEN_MODEL_ID", "huggingface-reasoning-qwen3-4b-instruct-2507"))
    qwen_model_version: str = field(default_factory=lambda: _env("DEMO_QWEN_MODEL_VERSION", "*"))
    qwen_instance: str = field(default_factory=lambda: _env("DEMO_QWEN_INSTANCE", "ml.g4dn.12xlarge"))
    # Reuse an existing triage endpoint by name instead of deploying (empty = deploy path).
    qwen_endpoint_name: str = field(default_factory=lambda: _env("DEMO_QWEN_ENDPOINT_NAME", ""))
    # Managed knowledge base name for the Chat_App.
    # Namespaced: apps.py REUSES a knowledge base that already carries this name
    # (_find_kb_by_name) rather than creating one, so an un-namespaced run would
    # re-ingest an earlier run's KB against its own S3 prefix.
    kb_name: str = field(
        default_factory=lambda: _env("DEMO_KB_NAME") or f"aim363{_ns_suffix()}-anycompany-products"
    )

    # Orchestration demo (slide 18). All read ONLY in the guard-on REAL path; local mode
    # never touches these. deploy_orchestrator stays OFF by default (like launch_training/
    # run_batch) so an accidental run deploys no AgentCore runtime.
    deploy_orchestrator: bool = field(default_factory=lambda: _flag("DEMO_DEPLOY_ORCHESTRATOR", False))
    # AgentCore runtime name constraint: alphanumeric + underscores only, NO hyphens, so
    # this namespaces with an underscore where everything else uses a dash.
    #
    # It was the only created resource left un-namespaced. `orchestrator.route` reuses a
    # runtime that already carries this name rather than creating one, so two people in a
    # shared account would have invoked each other's runtime -- pointed at whichever
    # source digest deployed last -- and each would have seen a plausible result.
    orchestrator_runtime_name: str = field(
        default_factory=lambda: _env("DEMO_ORCH_RUNTIME_NAME")
        or f"aim363_orchestrator{_ns_suffix('_')}"
    )
    # Reuse an existing orchestrator runtime by ARN instead of deploying (empty = deploy
    # path), mirroring qwen_endpoint_name reuse.
    orchestrator_agent_runtime_arn: str = field(default_factory=lambda: _env("DEMO_ORCH_RUNTIME_ARN", ""))
    # Inbound Cognito JWT authorizer for the runtime. When discovery URL is empty, inbound
    # auth is omitted and the artifact records "no inbound authorizer configured".
    cognito_discovery_url: str = field(default_factory=lambda: _env("DEMO_COGNITO_DISCOVERY_URL", ""))
    # Comma-separated allowed client ids -> list[str] (empties stripped out).
    cognito_allowed_clients: list[str] = field(
        default_factory=lambda: [c.strip() for c in _env("DEMO_COGNITO_ALLOWED_CLIENTS").split(",") if c.strip()]
    )

    def governed_prefix(self, version: str) -> str:
        return f"{self.prefix}/source/{version}"

    def copy_prefix(self, consumer: str, version: str) -> str:
        """S3 prefix for a consumer's OWN private copy of a version.

        The fragmented world made literal on storage: each consumer has its own
        duplicated pipeline under copies/<consumer>/<version>/, separate from the single
        governed source/<version>/. Three consumers -> three physical copies.
        """
        return f"{self.prefix}/copies/{consumer}/{version}"

    def missing(self, *names: str) -> list[str]:
        return [n for n in names if not getattr(self, n, "")]


AWS = AwsConfig()


def aws_settings_missing_reason() -> str:
    """One sentence naming the unset AWS settings, or "" when they are all present.

    Returned as data rather than raised, so a preflight can print it beside everything
    else it found and a notebook can decide whether to stop. `require_aws_settings` is
    the raising version for a cell that cannot proceed without them.
    """
    absent = AWS.missing(*(name for name, _, _ in AWS_SETTINGS))
    if not absent:
        return ""
    by_name = {name: (var, what) for name, var, what in AWS_SETTINGS}
    parts = [f"{by_name[n][0]} ({by_name[n][1]})" for n in absent]
    return ("This demo does not ship an account to run in, so these must be set before "
            "any AWS-mode notebook: " + "; ".join(parts) + ". Copy env.example.sh, fill "
            "in your own SageMaker Unified Studio domain, project and bucket, and source "
            "it before importing reinvent_demo.config. Local mode (notebooks 00 to 03, "
            "DEMO_MODE=local) needs none of them.")


def require_aws_settings() -> None:
    """Stop with that sentence if the AWS settings are not configured.

    Called by the AWS-mode notebooks before they touch a client. Failing here, by name,
    beats failing later inside a boto3 call: the previous behaviour defaulted to the
    author's domain, so a reader who skipped the setup got an AccessDenied about a domain
    id they had never seen and no indication of which variable to set.
    """
    reason = aws_settings_missing_reason()
    if reason:
        raise RuntimeError(reason)


# --------------------------------------------------------------------------
# boto3 wiring -- the one place sessions are created (boto3 imported lazily)
# --------------------------------------------------------------------------

_SESSION = None


# Why the requested profile is not the one in use, or "" when there is nothing to say.
# Recorded as data (not printed from inside aws_session) so the banner and preflight can
# show it and a notebook can explain itself.
PROFILE_NOTE: str = ""


def aws_session(refresh: bool = False):
    """Single boto3 Session honouring DEMO_AWS_PROFILE / AWS_PROFILE and the region.

    Every client goes through here, so there is exactly one answer to "which
    credentials am I using?". boto3 is imported lazily to keep this module free of AWS
    at import time (local mode never triggers it).

    A NAMED PROFILE THAT DOES NOT EXIST IS IGNORED, not fatal. The demo runs in two places
    with different identity models: a local kernel needs a named profile, while inside SMUS
    JupyterLab the kernel already IS the project role and no profile exists at all. boto3
    raises ProfileNotFound for a missing profile, so a default useful locally would break
    every SMUS run -- the environment the recording happens in. Falling back to the ambient
    credentials makes one committed default correct in both places; the reason lands in
    PROFILE_NOTE so the fallback is visible rather than silent.
    """
    global _SESSION, PROFILE_NOTE
    if _SESSION is None or refresh:
        import boto3

        profile = AWS.profile or None
        PROFILE_NOTE = ""
        if profile:
            try:
                available = boto3.Session().available_profiles
            except Exception as exc:  # noqa: BLE001  reason as data; treat as "none known"
                available = []
                PROFILE_NOTE = f"could not list local profiles ({type(exc).__name__})"
            if profile not in available:
                PROFILE_NOTE = (
                    f"profile {profile!r} is not configured here, so the ambient "
                    f"credentials are used instead"
                    + (f" (available: {', '.join(sorted(available))})" if available
                       else " (no named profiles found, which is normal inside SMUS)"))
                profile = None

        _SESSION = boto3.Session(profile_name=profile, region_name=AWS.region or None)
    return _SESSION


def effective_profile() -> str:
    """The profile actually in use, as a short string for the banner.

    Resolves the session so PROFILE_NOTE is populated. Never raises: in local mode, or
    without boto3, it reports what was requested rather than failing a banner print.
    """
    requested = AWS.profile
    if not IS_AWS:
        return requested or "(none)"
    try:
        aws_session()
    except Exception as exc:  # noqa: BLE001  a banner must not break the notebook
        return f"{requested or '(none)'} (session not resolvable: {type(exc).__name__})"
    if PROFILE_NOTE:
        return f"{requested or '(none)'} -> IGNORED: {PROFILE_NOTE}"
    return requested or "(none - ambient credentials)"


def aws_client(service: str):
    return aws_session().client(service)


# Cache for the resolved SageMaker execution role ARN. Like _SESSION, this keeps repeated
# calls in a notebook from re-hitting AWS. None = not yet resolved; "" = resolved to "no
# role" (a real, cached outcome, so we don't retry the SDK/STS every call).
_EXECUTION_ROLE: str | None = None


def _assumed_role_to_iam_role(arn: str) -> str:
    """Cheaply convert an assumed-role ARN to its underlying IAM role ARN, else return as-is.

    STS get_caller_identity returns an assumed-role ARN like
    `arn:aws:sts::ACCT:assumed-role/ROLE_NAME/SESSION`, which is NOT a role ARN the AWS
    APIs accept as `roleArn`/`role`. The corresponding IAM role ARN is
    `arn:aws:iam::ACCT:role/ROLE_NAME`. Only the simple, unambiguous shape is converted;
    anything else (including path-qualified roles we cannot reconstruct) is returned
    unchanged so the caller can surface whatever error AWS raises.
    """
    parts = arn.split(":")
    # arn : aws : sts : "" : ACCT : assumed-role/ROLE_NAME/SESSION
    if len(parts) == 6 and parts[2] == "sts" and parts[5].startswith("assumed-role/"):
        segments = parts[5].split("/")
        if len(segments) >= 2:
            account = parts[4]
            role_name = segments[1]
            return f"arn:aws:iam::{account}:role/{role_name}"
    return arn


def resolve_execution_role(refresh: bool = False) -> str:
    """Resolve the SageMaker execution role ARN for the guard-on deploy paths.

    Precedence:
      a. explicit override: `AWS.sm_execution_role_arn` (env DEMO_SM_EXEC_ROLE /
         DEMO_SMAI_EXECUTION_ROLE_ARN) if set and non-empty -- an explicit ARN always wins;
      b. the SMUS DataZone PROJECT role (`userRoleArn` on the project's environments),
         derived from AWS.domain_id / AWS.project_id. This is the role SageMaker actually
         trusts (its trust policy allows `sagemaker.amazonaws.com`), and it is what SMUS
         itself hands to JumpStart deploys. It is tried before the ambient guesses because,
         run from a local shell, those return the caller's own federated admin role. That
         role has no `sagemaker.amazonaws.com` trust, so SageMaker CANNOT assume it and
         CreateModel fails with "Could not access model data" even though the artifact
         exists;
      c. the SageMaker SDK: `sagemaker.session.Session().get_caller_identity_arn()`, which
         inside SMUS returns the ambient execution role with no configuration;
      d. secondary fallback: STS `get_caller_identity()["Arn"]` via `aws_session()`,
         converting a simple assumed-role ARN to its IAM role ARN where possible;
      e. if all fail, "".

    boto3 / sagemaker are imported LAZILY inside this function so importing `config` (local
    mode) never touches AWS. The result is cached in `_EXECUTION_ROLE` so repeated notebook
    calls do not re-hit AWS; pass `refresh=True` to bypass the cache.

    Never raises. On any SDK/STS failure the empty string IS the recorded outcome the caller
    acts on (it short-circuits to a clear available=False reason), so swallowing the
    exception here is intentional rather than an `except Exception: pass` that hides a bug.
    """
    global _EXECUTION_ROLE
    if _EXECUTION_ROLE is not None and not refresh:
        return _EXECUTION_ROLE

    # a. Explicit env override wins; no AWS call needed.
    override = AWS.sm_execution_role_arn
    if override:
        _EXECUTION_ROLE = override
        return _EXECUTION_ROLE

    # b. The SMUS DataZone project role -- the one SageMaker trusts. Tried before the
    # ambient guesses so a LOCAL run does not pick up a federation role SageMaker cannot
    # assume (see docstring). No-op when domain/project are unset or DataZone is unreachable.
    role = _datazone_project_role()
    if role:
        _EXECUTION_ROLE = role
        return _EXECUTION_ROLE

    # c. Ask the SageMaker SDK for the ambient execution role (the SMUS case).
    try:
        import sagemaker  # lazy: never imported in local mode

        role = sagemaker.session.Session().get_caller_identity_arn()
        if role:
            _EXECUTION_ROLE = role
            return _EXECUTION_ROLE
    except Exception:  # noqa: BLE001  see docstring: "" return IS the recorded outcome
        pass

    # d. Secondary fallback: whatever STS reports for the current identity.
    try:
        arn = aws_session().client("sts").get_caller_identity()["Arn"]
        if arn:
            _EXECUTION_ROLE = _assumed_role_to_iam_role(arn)
            return _EXECUTION_ROLE
    except Exception:  # noqa: BLE001  see docstring: "" return IS the recorded outcome
        pass

    # e. Nothing resolved: cache "" so we don't retry AWS on every call this run.
    _EXECUTION_ROLE = ""
    return _EXECUTION_ROLE


# Cache for the resolved Bedrock knowledge-base service role, same convention as
# _EXECUTION_ROLE. None = not yet resolved; "" = resolved to "no role".
_KB_ROLE: str | None = None

# A role under this path is provisioned by IAM Identity Center. Its trust policy is managed
# by SSO and CANNOT be edited, so no AWS service principal can ever be added to it.
_SSO_RESERVED_PATH = ":role/aws-reserved/sso.amazonaws.com/"


def unassumable_by_service_reason(arn: str) -> str:
    """Why `arn` can never be assumed by an AWS service principal, or "" if it might be.

    A cheap, offline structural check (no IAM call) for the two shapes that are hopeless
    regardless of permissions, so a caller can refuse BEFORE creating resources that are
    guaranteed to fail:

      * an IAM Identity Center reserved role (`role/aws-reserved/sso.amazonaws.com/...`):
        SSO owns the trust policy, so `bedrock.amazonaws.com` cannot be added to it. This
        is the one that bit us -- a local run resolved the caller's
        `AWSReservedSSO_AdministratorAccess_*` role and Bedrock answered "could not be
        assumed". Being an admin is irrelevant: this is about who may ASSUME the role, not
        what the role can do.
      * an IAM user (`:user/`): a user is not a role and cannot be assumed at all.

    Returns "" for anything else. "" means "no structural objection", NOT "verified
    assumable" -- the trust policy still has to name the service principal, which only
    IAM (or the service's own failureReasons) can confirm.
    """
    low = arn.lower()
    if _SSO_RESERVED_PATH in low:
        return ("it is an IAM Identity Center reserved role, whose trust policy is managed "
                "by SSO and cannot be edited to allow an AWS service principal")
    if ":user/" in low:
        return "it is an IAM user, not a role, so no service can assume it"
    return ""


# AgentCore Runtime is its OWN service principal, not Bedrock's. A role that Bedrock can
# assume is not automatically one AgentCore can assume, which is the trap: the SMUS project
# role trusts bedrock.amazonaws.com (added for the knowledge base) and CreateAgentRuntime
# still refuses it.
# docs: bedrock-agentcore/latest/devguide/runtime-permissions.html
AGENTCORE_SERVICE_PRINCIPAL = "bedrock-agentcore.amazonaws.com"


def service_principal_missing_reason(arn: str, principal: str) -> str:
    """Why `principal` cannot assume `arn`, or "" if it can (or if we could not tell).

    Complements `unassumable_by_service_reason`, which is a structural check with no IAM
    call. This one READS the trust policy, because the failure it catches is invisible
    structurally: a perfectly ordinary role that simply does not name the service.

    Worth the call because of where the failure lands otherwise. `create_agent_runtime`
    rejects the role with a ValidationException only AFTER the caller has built an arm64
    zip and uploaded it to S3, so the work is wasted and the message arrives last. Asked
    first, this turns it into one line before anything happens.

    Returns "" when the principal is named, and ALSO when the check itself could not run
    (no iam:GetRole, no credentials, a transient error). A check that cannot answer must
    not block a deploy that might have worked; the caller records what it learned and
    proceeds. Never raises.
    """
    if not arn or not principal:
        return ""
    structural = unassumable_by_service_reason(arn)
    if structural:
        return f"{principal} cannot assume {arn}: {structural}"
    if ":role/" not in arn:
        return ""

    role_name = arn.split(":role/", 1)[1].split("/")[-1]
    try:
        iam = aws_client("iam")
        doc = iam.get_role(RoleName=role_name)["Role"]["AssumeRolePolicyDocument"]
    except Exception:  # noqa: BLE001  cannot tell -> do not block; caller records it
        return ""

    statements = doc.get("Statement") or []
    if isinstance(statements, dict):
        statements = [statements]
    trusted: set[str] = set()
    for st in statements:
        if st.get("Effect") != "Allow":
            continue
        svc = (st.get("Principal") or {}).get("Service")
        if isinstance(svc, str):
            trusted.add(svc)
        elif isinstance(svc, list):
            trusted.update(s for s in svc if isinstance(s, str))
    if principal in trusted:
        return ""

    # Name a trusted service whose first label overlaps the one we want. That is the
    # whole confusion in this failure: bedrock.amazonaws.com is trusted and
    # bedrock-agentcore.amazonaws.com is a different service, and a reason that only says
    # "not trusted" invites a second look at a trust policy that already mentions
    # "bedrock".
    want = principal.split(".")[0]
    near = sorted(s for s in trusted
                  if (lambda a: want.startswith(a) or a.startswith(want))(s.split(".")[0]))
    hint = (f" The role DOES trust {', '.join(near)}, which is a different service."
            if near else "")
    account = arn.split(":")[4] if arn.count(":") >= 4 else "<your-account-id>"
    return (f"the trust policy of {role_name} does not allow {principal} to assume it."
            f"{hint} Add a statement allowing {principal} with sts:AssumeRole, conditioned "
            f"on aws:SourceAccount={account} and ArnLike aws:SourceArn "
            f"arn:aws:bedrock-agentcore:{AWS.region}:{account}:*")


def update_receipt(path: pathlib.Path, updates: dict) -> dict:
    """Merge `updates` into the receipt at `path`, write it back, and return the result.

    Receipts record WHAT A RUN CREATED in AWS, and notebook 99 deletes by recorded id, so
    losing an entry orphans a billable resource. Replacing the file wholesale loses every
    entry the current run did not happen to set.

    That is not hypothetical. Notebook 05's apps receipt was rebuilt from a literal each
    run and written at step 6, so a run that recorded an AgentCore runtime at step 11 had
    that entry erased by the next run's step 6. Observed with the runtime still READY and
    billing, and `"orchestration": null` left on disk.

    An entry is only overwritten by a TRUTHY value. A run that created no triage endpoint
    must not erase the one a previous run recorded; removing an entry is teardown's job,
    once the resource is actually gone. Keeping a stale entry costs one failed delete whose
    reason notebook 99 records. Dropping a live one costs a resource nothing can find.
    """
    import json  # lazy: config is imported in local mode by code that needs no json

    existing: dict = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text())
            if isinstance(loaded, dict):
                existing = loaded
        except (OSError, ValueError):
            # An unreadable receipt is not a reason to lose this run's ids. Start from
            # what we have; the write below replaces the unparseable file.
            existing = {}
    merged = dict(existing)
    for key, value in updates.items():
        if value or key not in merged:
            merged[key] = value
    path.write_text(json.dumps(merged, indent=2, default=str))
    return merged


def resolve_kb_role(refresh: bool = False) -> str:
    """Resolve the service role Bedrock assumes for the managed knowledge base.

    Deliberately NOT `resolve_execution_role()`. That resolver answers "which role does
    SageMaker use", and its later fallbacks end at the CALLER's own identity, which is
    correct-ish for SageMaker inside SMUS and actively wrong for Bedrock: a knowledge base
    needs a role whose trust policy names `bedrock.amazonaws.com`, and the caller's
    federation role never does. Reusing it created a knowledge base plus a data source that
    failed with "The knowledge base role ... could not be assumed".

    Precedence:
      a. explicit override `AWS.kb_role_arn` (env DEMO_KB_ROLE_ARN) -- the local-run path,
         and the escape hatch when the project role cannot be used;
      b. the SMUS DataZone project role (`userRoleArn`). Editable, and it already reads the
         governed S3 prefix, so it is the natural home for a `bedrock.amazonaws.com` trust
         statement. NOTE: it ships trusting `sagemaker.amazonaws.com` only, so this
         resolves the right ARN but the trust policy still has to be extended once (see
         RUNBOOK). Resolving it needs DataZone access, which a local non-member session
         does not have -- hence (a) for local runs;
      c. "" -- no guess. There is no STS fallback on purpose: it can only ever return the
         caller, which is the bug this function exists to avoid.

    Never raises; "" IS the recorded outcome the caller turns into a clear reason.
    """
    global _KB_ROLE
    if _KB_ROLE is not None and not refresh:
        return _KB_ROLE

    override = AWS.kb_role_arn
    if override:
        _KB_ROLE = override
        return _KB_ROLE

    _KB_ROLE = _datazone_project_role()
    return _KB_ROLE


def _datazone_project_role() -> str:
    """Return the SMUS project's `userRoleArn`, or "" if it cannot be resolved.

    Reads the DataZone environments for AWS.domain_id / AWS.project_id and returns the
    `userRoleArn` provisioned resource -- the `datazone_usr_role_*` role whose trust policy
    allows `sagemaker.amazonaws.com`, so SageMaker can assume it for a JumpStart deploy.
    This mirrors `aws.GovernedProductAWS._project_role`. Returns "" (never raises) when
    domain/project are unset, DataZone is unreachable, or no environment carries the role,
    so the caller falls through to the next resolution step.
    """
    domain = AWS.domain_id
    project = AWS.project_id
    if not domain or not project:
        return ""
    try:
        dz = aws_session().client("datazone")
        envs = dz.list_environments(domainIdentifier=domain, projectIdentifier=project)
        for e in envs.get("items", []):
            ge = dz.get_environment(domainIdentifier=domain, identifier=e["id"])
            for pr in ge.get("provisionedResources") or []:
                if pr.get("name") == "userRoleArn" and pr.get("value"):
                    return pr["value"]
    except Exception:  # noqa: BLE001  "" return IS the recorded outcome (see caller)
        return ""
    return ""


_CREDENTIAL_SOURCE = {
    "env": "environment variables (AWS_ACCESS_KEY_ID / AWS_SESSION_TOKEN)",
    "shared-credentials-file": "~/.aws/credentials",
    "config-file": "~/.aws/config",
    "assume-role": "assumed role via shared config",
    "sso": "IAM Identity Center (SSO)",
    "iam-role": "instance / container role (ambient)",
    "container-role": "container role (ambient)",
}


def credential_source() -> str:
    """Where the credentials actually came from -- the question that matters when a
    notebook kernel and the terminal beside it disagree."""
    try:
        creds = aws_session().get_credentials()
        if creds is None:
            return "none found"
        method = getattr(creds, "method", "unknown")
        return f"{method} -- {_CREDENTIAL_SOURCE.get(method, 'see botocore resolution order')}"
    except Exception as exc:  # noqa: BLE001
        return f"unresolved ({type(exc).__name__})"


def whoami() -> dict:
    """Resolved identity for this session. Print it before trusting any AWS result."""
    base = {
        "profile": AWS.profile or "(none - default resolution chain)",
        "credential_source": credential_source(),
    }
    try:
        s = aws_session()
        ident = s.client("sts").get_caller_identity()
        ident.pop("ResponseMetadata", None)
        return {**base, "region": s.region_name, "account": ident.get("Account"),
                "arn": ident.get("Arn")}
    except Exception as exc:  # noqa: BLE001
        return {**base, "region": AWS.region, "error": f"{type(exc).__name__}: {exc}"}


def require_aws_config() -> list[str]:
    """Return the list of missing required settings for an aws-mode run (empty = ok)."""
    return AWS.missing("domain_id", "project_id", "bucket")


# --------------------------------------------------------------------------
# Personas (the deck's cast)
# --------------------------------------------------------------------------

PERSONAS = {
    "dana": {"name": "Dana", "role": "Data product owner / data engineer"},
    "raj": {"name": "Raj", "role": "Chat assistant (RAG) team"},
    "mei": {"name": "Mei", "role": "Triage model (SageMaker endpoint) team"},
    "leo": {"name": "Leo", "role": "Refund agent (tool use) team"},
}


def banner() -> str:
    lines = [
        f"DEMO_MODE          : {MODE}",
        # Unnamespaced is correct in your own account and a hazard in a shared one, and
        # the old "(none - the shared demo objects)" did not say which. The names are not
        # merely shared: `aws.dedupe_listings` deletes other assets carrying a published
        # name, `ensure_glue_table` rewrites a conflicting table's LOCATION, and the
        # orchestrator reuses a runtime by name. Each succeeds silently against someone
        # else's objects.
        f"namespace          : "
        + (NAMESPACE if NAMESPACE else
           "(none) - every created name is shared; set DEMO_NAMESPACE if this "
           "account has other users"),
        f"asset prefix       : {ASSET_PREFIX}",
        f"state dir          : {STATE_DIR}",
        f"company            : {COMPANY}",
        f"daily interactions : {DAILY_INTERACTIONS:,}",
        f"products / tickets : {SIZING.n_products:,} / {SIZING.n_tickets:,}",
        f"descriptions moved : {DESCRIPTIONS_REWRITTEN} (v1 -> v2 marketing rewrite)",
        f"consumers          : " + ", ".join(f"{v['name']} ({v['pattern']})" for v in CONSUMERS.values()),
    ]
    if IS_AWS:
        lines += [
            f"region             : {AWS.region}",
            f"aws profile        : {effective_profile()}",
            f"domain / project   : {AWS.domain_id or '<UNSET>'} / {AWS.project_id or '<UNSET>'}",
            f"bucket             : {AWS.bucket or '<UNSET>'}",
            f"s3 prefix          : {AWS.prefix}",
            f"data product       : {DATA_PRODUCT_NAME}",
            f"knowledge base     : {AWS.kb_name}",
            f"bedrock model      : {AWS.bedrock_model_id}",
            billable_guard_summary(),
        ]
    else:
        lines.append("(local mode: no AWS calls will be made)")
    return "\n".join(lines)


# The guards that CREATE BILLABLE RESOURCES, with what each one makes and which notebook
# can delete it again. Order is the order a run hits them.
BILLABLE_GUARDS = (
    ("DEMO_BUILD_KB", "build_kb", "a managed knowledge base", "99 deletes it"),
    ("DEMO_DEPLOY_TRIAGE", "deploy_triage", "a Qwen GPU endpoint", "99 deletes it"),
    ("DEMO_DEPLOY_ORCHESTRATOR", "deploy_orchestrator", "an AgentCore runtime", "99 deletes it"),
    ("DEMO_RUN_BATCH", "run_batch", "a Bedrock batch job", "NOT deleted by 99"),
    ("DEMO_LAUNCH_TRAINING", "launch_training", "a SageMaker fine-tune (GPU)", "NOT deleted by 99"),
)


def billable_guard_summary() -> str:
    """Spell out which billable guards are ON, and what each will create.

    The banner used to carry these as two quiet rows among nineteen
    ("launch training    : True   run batch: True"), which is how a run with a GPU
    fine-tune enabled reads the same as a run that creates nothing. Anything that spends
    money on a default-looking run should be hard to miss, and the two guards notebook 99
    cannot clean up should say so where they are switched on, not only in the RUNBOOK.
    """
    on, off = [], []
    for env_name, attr, creates, teardown in BILLABLE_GUARDS:
        (on if getattr(AWS, attr, False) else off).append((env_name, creates, teardown))
    if not on:
        return ("billable guards    : all OFF (the live cells print their plan and create "
                "nothing)")
    rows = [f"billable guards    : {len(on)} ON, {len(off)} off"]
    for env_name, creates, teardown in on:
        rows.append(f"  ON  {env_name:26} -> creates {creates} ({teardown})")
    if off:
        rows.append("  off " + ", ".join(e for e, _, _ in off))
    return "\n".join(rows)
