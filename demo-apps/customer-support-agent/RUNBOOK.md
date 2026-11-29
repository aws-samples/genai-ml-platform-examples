# AIM363 demo — end-to-end runbook

Two tracks: **local rehearsal** (Kiro, no AWS, seconds) and the **real AWS run** in
SMUS. Run everything from the repo root with `python3`.

First time:

```bash
python3 -m pip install -r requirements.txt
```

**If you are running the notebooks rather than the scripts, install into the kernel's
interpreter.** A Jupyter kernel is often a different Python from your shell — installing in
a terminal will not fix a notebook. In the notebook's first cell:

```python
%pip install -r requirements.txt
import sys; print(sys.executable)
```

`source.write()` fails with this exact remedy if `pandas` or `pyarrow` is missing. The same
trap applies inside a SMUS kernel. Verified on pandas 2.3.3 and 3.0.5 — identical figures.

---

## The two notebook families

| Notebooks | Mode | Where they run | Purpose |
|---|---|---|---|
| `00`–`03` | `local` | **Kiro / local (Track A)** | deterministic rehearsal; validate logic, demo with no AWS |
| `04`,`05`,`06`,`99` | `aws` | **SMUS (Track B)** | the real run / recording |

They are parallel stories: `00`→`05` (current-state + drift), `01`→`05` (governed fix),
`02`→`06` (cost levers), `03`→`05`/`06` (scoreboard). The AWS side folds several beats
into fewer notebooks because publish + inference are heavier. **`00`–`03` are not part of
the SMUS recording** — they are the local rehearsal.

| Local (`nbsrc`) | Talk beat |
|---|---|
| `00_current_state` | Opening + Beat 1 (three copies, drift, "same product two answers") |
| `01_governed_solution` | §2-3 + Beats 2-3 (one governed product, eval gate) |
| `02_cost_levers` | §4 + Beat 4 (caching / batch / distillation, projected) |
| `03_scoreboard` | Beat 5 (before/after board) |

## Your own settings: `demo_local.env`

Values that must not be committed (account ids, role ARNs, your namespace, a cost guard
you switched on) go in a gitignored `demo_local.env` at the repo root:

```bash
cp demo_local.env.example demo_local.env
```

The AWS notebooks (`04`, `05`, `06`, `99`) read it in the setup cell and print what it
applied, so the run's inputs are visible before anything happens. Precedence, highest
first:

1. the real environment (a shell export, or a variable already set in the kernel)
2. `demo_local.env`
3. the notebook's own defaults in the setup cell

Only `DEMO_*` and `AWS_*` keys are read; anything else is reported and ignored, so a
settings file cannot repoint `PATH` or `PYTHONPATH` and change what the kernel runs.

**It is not for secrets.** Access keys and session tokens belong in the AWS credential
chain; name a profile with `DEMO_AWS_PROFILE` and let boto3 resolve it.

**Restart the kernel after editing it.** `config` instantiates `SIZING`, `COST` and `AWS`
at import, so a value applied after that import is a silent no-op. This is the same reason
the file is read above the package import rather than anywhere later.

Why not just edit the notebook? Because `notebooks/*.ipynb` is generated, so
`build_notebooks.py` discards the edit, and `nbsrc` is committed, so putting an account id
or `DEMO_DEPLOY_ORCHESTRATOR=1` there ships it to everyone.

---

## Where state lands

| Directory | Written when |
|---|---|
| `.demo_state/` | an `nbsrc` source is run directly, or a notebook runs inside SMUS |
| `.demo_state-local/` | running via `run_local_tests.py`, which sets `DEMO_STATE_DIR` |

Both are gitignored and fully regenerable. Track B's artefacts (`aws_publish.json`,
`scoreboard.md`) land in `.demo_state/` because notebooks `04`–`06` run as notebooks.

---

## Track A — local rehearsal (no AWS)

Fast loop for iterating on logic. Deterministic rule-based stand-ins; no GPU, no API.
`run_local_tests.py` runs notebooks **`00 → 01 → 02 → 03`** in order (as scripts), then
runs `local_checks.py`, then prints the final scoreboard. To step through the story
instead, open `notebooks/00..03.ipynb` in Jupyter and Run All.

```bash
python3 build_notebooks.py            # nbsrc/*.py  ->  notebooks/*.ipynb
python3 run_local_tests.py            # clean state, run 00->03, check, print the scoreboard
python3 run_local_tests.py --keep     # reuse existing state
```

- Output scoreboard: `.demo_state-local/scoreboard.md`
- Edit the **`.py` sources in `nbsrc/`**, never the generated `.ipynb`. Rebuild after edits —
  `local_checks.py` fails if you forget.

### What `local_checks.py` asserts

49 checks, no credentials required. Runs as the last step of `run_local_tests.py`, or
standalone:

```bash
DEMO_STATE_DIR=.demo_state-local python3 local_checks.py
```

1. **Glue table `LOCATION` matches the on-disk parquet layout.** Both sides derive from
   `source.table_dir()`. They disagreed once: the parquet was written flat at the version
   root while `LOCATION` pointed at `tables/<name>/`, so both governed tables were
   registered over a prefix containing zero objects. Every AWS call succeeded, which is why
   nobody noticed.
2. **The headline scoreboard figures.** Declared in `EXPECTED_SCOREBOARD`. Overriding an
   input via env (e.g. `DEMO_SEED=1`) **skips** these with a printed reason — a sensitivity
   experiment is not a regression. Changing a default in `config.py` **fails** them, and
   names which figures moved.
3. **`notebooks/*.ipynb` match `nbsrc/*.py`.** Read-only; it never rebuilds for you.

Expected local scoreboard (illustrative, deterministic on seed `20261203`):

| Metric | Current | Governed |
|---|---|---|
| Triage accuracy on rewritten products | 0% | 100% |
| Triage queue accuracy (overall) | 84.3% | 99.4% |
| Refund decision accuracy | 64.8% | 100% |
| Refunds wrongly approved | 398 | 0 |
| Cross-app consistency (affected) | 12.1% | 100% |
| Time to detect drift | 4,320 min | 8 min |
| Token volume per day | 1,594,500 | 1,372,500 |
| Serving cost per day | $6.77 | $4.20 (−38%) |
| Copies of the source | 3 | 1 |

The eval gate flags `['triage', 'refund']` before promotion.

---

## Track B — real AWS run in SMUS

Preconfigured for the live domain (overridable via env / `env.local.sh`):

| Setting | Value |
|---|---|
| region | `us-west-2` |
| setting | where to find it |
|---|---|
| domain | the `dzd-...` id in your SageMaker Unified Studio URL |
| project | the project id inside that domain |
| bucket | the domain's resources bucket, named `...-<your-account-id>` |
| models | `us.amazon.nova-lite-v1:0` (serving), `us.amazon.nova-micro-v1:0` (student) |

### 0. Prepare

**In the Kiro terminal (local machine):** generate the notebooks to upload. This is a
plain file transform (`nbsrc/*.py` → `notebooks/*.ipynb`); no AWS, no env needed.

```bash
python3 build_notebooks.py
```

Then upload this folder (including the freshly generated `notebooks/`) into **SMUS
JupyterLab**, in the project.

**Inside SMUS: no `source env` and no shell exports.** Run the notebooks *as notebooks*
(Run All). Each one self-configures in its first cell (`DEMO_MODE=aws`, region, domain,
project). The only env you might set inside SMUS are the knobs — `DEMO_AWS_EVAL_SAMPLE`,
and the guard vars/roles for live batch/training — via a notebook cell or the JupyterLab
terminal.

> `env.example.sh` / `env.local.sh` and `source env.local.sh` are only for running the
> notebook `.py` sources **as scripts from a shell**. They are not part of the SMUS flow.

### 1. `04_aws_setup_and_publish` — publish the governed product

**Run as the SMUS project role, not admin.** The identity cell prints the caller ARN;
confirm it before anything mutates.

Creates: S3 upload of source v1 → 2 Glue tables + 3 S3 object collections → 1 data
product → publish (waits for ACTIVE) → self-subscribe. Writes
`.demo_state/aws_publish.json`.

The notebook ends with a **quiet-degradation check**. Two things publish successfully
while being useless, so they are reported explicitly:

- a collection with no S3 `connectionId` — the asset and listing look healthy, but a
  subscription grants no S3 access (expected when not the project role);
- any non-fatal discovery failure (project role, S3 connection, existing data product),
  printed with its reason and consequence rather than swallowed.

**Verify the tables actually have data.** This is the one thing the local checks cannot
confirm. From the project, query both tables:

```sql
SELECT count(*) FROM aim363_triage_labels;      -- expect 3000
SELECT count(*) FROM aim363_customer_profiles;  -- expect 800
```

Open the **SageMaker Catalog UI** here: the asset and data-product page is what §2 describes, and it shows the published product as a real catalog entry rather than a claim.

### 2. `05_aws_consumers_and_drift` — correctness before/after (real Bedrock)

The authoritative scoreboard **for correctness**. For tighter numbers, use a larger sample
so the drift gap is clean and stable:

```bash
export DEMO_AWS_EVAL_SAMPLE=250     # default 40; larger = tighter numbers, more calls
```

Shows Beat 1 (same product, two answers), then current vs governed queue accuracy,
refund correctness, and per-workload cost. Writes `.demo_state/scoreboard.md`.

It also reports **answer provenance**: the share of graded answers read from the model's
own output. An answer that cannot be parsed is counted as a miss, never filled in from the
expected value. If that rate is low, the accuracy numbers say more about parsing than about
the data architecture — check it before trusting the board.

### 3. `06_aws_cost_levers_live` — Beat 4 (cost levers)

- **Prompt caching**: measured live (real `cacheWrite`/`cacheRead` tokens). No guard.
- **Batch inference**: gated by `DEMO_RUN_BATCH`. Off → prints the plan + projected 50%
  saving. On (with a batch role) → submits a real job.
- **Fine-tune / distillation**: gated by `DEMO_LAUNCH_TRAINING`. Off → dataset + exact
  job plan. On (with a SageMaker role) → launches.

> **Run order matters for cost.** Evidence records are keyed `(kind, phase, key)`, so the
> last write wins — and `06` writes `daily_cost` and `daily_tokens` for **both** phases,
> overwriting whatever `05` recorded. So `05` owns correctness and `06` owns cost, and if
> you run `06` after `05` the cost rows on the board are `06`'s. Giving them distinct keys
> is backlog item **B6**; until then, be deliberate about the order.

**Recommended:** keep batch/training gated OFF on a first run and show
the plans + projected savings. To show a *real completed* batch job as an artifact:

```bash
# once, ahead of time:
export DEMO_RUN_BATCH=1
export DEMO_BATCH_ROLE_ARN=arn:aws:iam::123456789012:role/<bedrock-batch-service-role>
# run 06, note the printed job_arn, wait for it to finish, then:
export DEMO_BATCH_JOB_ARN=<that-arn>   # 06's reattach cell shows its status + graded accuracy
```

### 4. `99_cleanup` — remove the published product

Starts in `DRY_RUN = True`: it lists exactly what would be deleted and changes nothing.
Read that, then set `DRY_RUN = False` and re-run. Deletes the data-product listing → data
product → asset listings → assets. S3 objects and Glue tables are left in place (cheap,
reused across runs).

---

## Cost guards (all off by default)

| Env var | Enables | Also needs |
|---|---|---|
| `DEMO_RUN_BATCH=1` | submit a real Bedrock batch job | `DEMO_BATCH_ROLE_ARN` |
| `DEMO_LAUNCH_TRAINING=1` | launch a real SageMaker fine-tune / Bedrock distillation | `DEMO_SM_EXEC_ROLE`, or `DEMO_SMAI_EXECUTION_ROLE_ARN` as a fallback |
| `DEMO_AWS_EVAL_SAMPLE=N` | number of live Bedrock calls in `05` (default 40) | — |

---

## Knowledge base role

Notebook `05`'s chat backend creates a Bedrock **managed knowledge base**, and Bedrock
assumes a role to read the governed S3 prefix. That role is **not** the SageMaker
execution role: Bedrock requires `bedrock.amazonaws.com` in the trust policy, SageMaker
requires `sagemaker.amazonaws.com`. Passing the wrong one produces:

```
The knowledge base role <arn> could not be assumed. Verify the role exists and that its
trust policy allows the bedrock.amazonaws.com service principal to call sts:AssumeRole.
```

`config.resolve_kb_role()` takes `DEMO_KB_ROLE_ARN` if set, else the SMUS project role. It
never falls back to the caller's own identity, because a federation or SSO role can never
be assumed by a service. In particular an `AWSReservedSSO_*` role is rejected outright:
IAM Identity Center owns its trust policy, so `bedrock.amazonaws.com` cannot be added to
it, and being an administrator does not change that.

### Inside SMUS

The project role is auto-detected. It ships trusting `sagemaker.amazonaws.com` only, so
**add the Bedrock trust statement once**. Find the role, then extend its trust policy:

```bash
aws datazone list-environments --domain-identifier "$DEMO_DOMAIN_ID" \
    --project-identifier "$DEMO_PROJECT_ID" --query 'items[].id' --output text

aws datazone get-environment --domain-identifier "$DEMO_DOMAIN_ID" \
    --identifier <env-id> \
    --query "provisionedResources[?name=='userRoleArn'].value" --output text
```

Add this statement to that role's existing trust policy (keep the statements already
there, or SMUS and SageMaker stop working):

```json
{
  "Effect": "Allow",
  "Principal": { "Service": "bedrock.amazonaws.com" },
  "Action": "sts:AssumeRole",
  "Condition": {
    "StringEquals": { "aws:SourceAccount": "<account-id>" },
    "ArnLike": { "aws:SourceArn": "arn:aws:bedrock:<region>:<account-id>:knowledge-base/*" }
  }
}
```

The `aws:SourceAccount` / `aws:SourceArn` conditions are confused-deputy protection. Keep
them: without them any Bedrock caller in any account could use the role.

### From a local kernel

The project-role lookup needs DataZone project membership, which a local admin session
usually lacks, so set the ARN explicitly:

```bash
export DEMO_KB_ROLE_ARN=arn:aws:iam::<account-id>:role/<kb-role>
```

Point it at the project role (once it trusts Bedrock) or at a purpose-built role. Either
way the role needs `s3:GetObject` and `s3:ListBucket` on the governed prefix, and the
**caller** needs `iam:PassRole` for it.

The `kb_role` preflight check in `05` reports all of this read-only before anything is
created: blocked when no role resolves, when the role is structurally unassumable, or when
its trust policy omits `bedrock.amazonaws.com`; warn when `iam:GetRole` is denied so the
policy cannot be read.

### S3 permissions for the role

Trust is only half of it. Bedrock then reads S3 as that role, and a denial shows up as a
`FAILED` data source:

```
The knowledge base role <arn> was denied access to s3://<bucket>/.
Grant the role s3:ListBucket on the bucket and s3:GetObject on its objects.
```

The data source is scoped to the governed prefix via
`filterConfiguration.inclusionPrefixes`, so the role only needs its own prefix, not the
whole bucket. This matters because `DEMO_BUCKET` is normally the SMUS **platform
domain-resources bucket**, shared across every project in the domain. The role needs:

```json
[
  { "Effect": "Allow", "Action": "s3:ListBucket",
    "Resource": "arn:aws:s3:::<bucket>",
    "Condition": { "StringLike": { "s3:prefix": "<domain-id>/<project-id>/dev/aim363-demo/*" } } },
  { "Effect": "Allow", "Action": "s3:GetObject",
    "Resource": "arn:aws:s3:::<bucket>/<domain-id>/<project-id>/dev/aim363-demo/*" }
]
```

`s3:ListBucket` is a bucket-level action, so its `Resource` is the bucket ARN with no key
suffix; the `s3:prefix` condition is what keeps it from listing the rest of the domain.
`s3:GetObject` is object-level and takes the `/*` suffix. Getting those two the wrong way
round is the usual cause of a denial that looks like a missing grant.

The project role usually already holds equivalent grants for its own prefix, in which case
the prefix scoping alone resolves this. Check the bucket policy too: an explicit `Deny`
there overrides any `Allow` in the role.

---

## Troubleshooting

- **`CreateAsset` / subscription AccessDenied in `04`** — you are not running as the SMUS
  project role. DataZone membership is separate from IAM admin. Run inside SMUS as the
  project user, or add your principal to the project. `04`'s warning cell names the exact
  failure and its consequence.
- **Data product listing never goes ACTIVE** — a known SMUS behaviour where a publish is
  accepted then silently never materialises. Bump `DEMO_DATA_PRODUCT_NAME` to force a
  fresh entity and re-run `04`; the member assets are fine to reuse.
- **S3 object-collection subscription grants nothing** — the collection asset needs
  `connectionDetail.connectionId` pointing at the project's S3 connection whose prefix is
  registered as an S3 Access Grants location. `find_s3_connection()` resolves it when run
  as the project role; it returns None for a non-member (e.g. admin), which is expected and
  now reported with its reason.
- **A Glue table returns zero rows** — check the table's `LOCATION` against where the
  parquet actually landed. `local_checks.py` asserts these agree, so run it first; if it
  passes and the query is still empty, the upload did not complete.
- **Bedrock `ResourceNotFoundException` on a model id** — that model/inference profile is
  not enabled in the account. Nova (`us.amazon.nova-*`) is enabled; enable others in the
  Bedrock console or override `DEMO_BEDROCK_MODEL_ID`.
- **Noisy `05` numbers** — the sample is too small. Raise `DEMO_AWS_EVAL_SAMPLE`. If the
  answer-provenance rate is also low, the problem is parsing, not sample size.
- **`ModuleNotFoundError: sagemaker`** — only needed when `DEMO_LAUNCH_TRAINING=1` or
  `DEMO_DEPLOY_TRIAGE=1`; the plan paths import it lazily. Install it in the SMUS kernel
  with `pip install 'sagemaker>=2.198,<3'` to run for real.
- **`sagemaker_sdk BLOCKED ... No module named 'sagemaker.jumpstart'`** — you have SDK
  **v3** installed, not a missing package. v3 removed the `sagemaker.jumpstart` namespace
  that the triage deploy and the fine-tune launch both use. Fix it in the kernel:
  `%pip install -q 'sagemaker>=2.198,<3'`, then **restart the kernel** (a kernel that
  already imported v3 keeps it in memory) and run `05` from the top. Notebook `05` Step 0
  does this for you and checks for `sagemaker.jumpstart` rather than `sagemaker`, so it
  corrects a v3 kernel instead of skipping it.
- **`The knowledge base role ... could not be assumed`** — the role passed to the managed
  knowledge base is not trusted by Bedrock. See **Knowledge base role** below; the
  `kb_role` preflight check now catches this before anything is created.
- **`chat: data source <id> is FAILED, so ingestion cannot start`** — the managed S3
  connector failed to create. The message now carries the service's own `failureReasons`,
  which is the text that says what to fix (commonly S3 access for the knowledge base role,
  or a bucket/prefix that does not exist). The failed source is never reused: a re-run
  abandons it and creates a fresh one under a suffixed name, so you are not stuck in a
  loop. Delete the failed source when convenient; it holds the base name until then.
  To read the reasons for an existing failed source without re-running `05`:

  ```bash
  aws bedrock-agent get-data-source --knowledge-base-id <kb-id> \
      --data-source-id <ds-id> --query 'dataSource.[status,failureReasons]'
  ```

- **`ConflictException: You cannot start a...` on `start_ingestion_job`** — this was the
  old shape of the failure above: ingestion was attempted against an already-FAILED data
  source, so the real cause was hidden behind a generic conflict and truncated out of the
  message. If you still see it, the data source status is the thing to look at first.
- **`local_checks.py` says a notebook is stale** — run `python3 build_notebooks.py` and
  commit both the source and the regenerated `.ipynb`.

---

## What is real vs modelled in AWS mode

- **Real:** the governed data product in SMUS (S3 + Glue + SageMaker Catalog + data
  product + publish + subscription); the three consumers as Bedrock Converse calls with
  measured tokens; the drift (same model, stale vs live description snapshot); prompt
  caching; the batch job and fine-tune/distillation when their guards are on.
- **Modelled:** for the eval gate the triage app is served in instruction form so the
  gate runs without a GPU, with staleness carried in the data exactly as it would be in
  the weights.
- **Measured honestly:** no graded answer is ever derived from ground truth. Unparseable
  answers count as misses and the provenance rate reports how often that happened.
- **Not measured:** distillation quality. The lever is a per-token price ratio; there is no
  teacher-vs-student accuracy comparison yet (backlog **B7**).
