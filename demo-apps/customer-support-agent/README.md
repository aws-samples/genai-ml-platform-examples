# AIM363 demo: your data is your AI advantage

Companion code for the re:Invent chalk talk **AIM363, Your data is your AI advantage**.
It builds the **AnyCompany running example** as executed code: three GenAI apps over
the same support data, the drift that breaks them, and the governed single source that
fixes them.

## See what it produces, before running anything

[**demos/demo_console.html**](./demos/demo_console.html) is a built copy of the demo
console: five screens, one per beat, rendered entirely from records a real AWS run wrote.
Download it and open it in a browser. One file, no server, no network, nothing to install.

It renders and never computes. Every figure on it is a string the notebooks formatted, so
the same checks that guard the numbers guard what the screen says. A beat with no captured
records says which records are missing rather than showing a plausible value.

The account id, domain, project and home path in that copy were replaced with
placeholders, which the footer states. The source URIs on it therefore will not resolve.
Rebuild it against your own run with:

```bash
DEMO_MODE=aws python3 -m reinvent_demo.demo_console --open
```

## Start here: run it for free

Notebooks 00 to 03 need **no AWS account, no credentials and no spend**. They generate
the data, reproduce the drift, run the evaluation gate and print the whole scoreboard,
deterministically, with rule-based stand-ins for the three apps:

```bash
python3 run_local_tests.py     # runs notebooks 00 -> 03, then 63 checks
```

Read the scoreboard that produces before deciding whether the AWS path is worth it. The
local run is a rehearsal of the data mechanics, not model evidence, and every screen it
produces says so.

## What the AWS path costs

Notebooks 04 to 06 create real resources in **your** account. Two of them bill until you
delete them, and neither is cheap:

| Resource | What creates it | Guard | Rough cost | Deleted by |
|---|---|---|---|---|
| S3 objects, Glue tables, DataZone assets | **notebook 04** | none | pennies of storage | notebook 99 |
| Bedrock knowledge base + OpenSearch Serverless collection | notebook 05 | `DEMO_BUILD_KB`, **on** | **dollars per hour** for the minimum OCUs | notebook 99 |
| SageMaker JumpStart endpoint (`ml.g4dn.12xlarge`) | notebook 05 | `DEMO_DEPLOY_TRIAGE`, **on** | **dollars per hour**, continuously | notebook 99 |
| AgentCore runtime | notebook 05 | `DEMO_DEPLOY_ORCHESTRATOR`, **on** | per invocation | notebook 99 |
| Bedrock Converse calls | notebooks 05, 06 | none | cents per run at the default sample of 40 tickets | n/a, per call |
| Bedrock batch job | notebook 06 | `DEMO_RUN_BATCH`, **off** | cents | n/a, per job |
| SageMaker fine-tune / Bedrock distillation | notebook 06 | `DEMO_LAUNCH_TRAINING`, **off** | dollars per job | notebook 99 |

**Notebook 04 creates nothing that bills by the hour.** It publishes the governed data
product: S3 objects, Glue tables and DataZone assets. Run it on its own to see the
governance half of the demo for the price of some S3 storage.

The two hourly resources are both created by notebook 05, and both guards are **on** by
default because the demo cannot show real serving without them. Set `DEMO_BUILD_KB=0` and
`DEMO_DEPLOY_TRIAGE=0` to run notebook 05 on the Converse fallback instead: the
correctness rows still work, the retrieval and endpoint rows report that no backend was
called. `config.banner()` prints which guards are on every time a notebook starts.

**Delete everything when you are done.** `99_cleanup` defaults to `DRY_RUN = True`, which
prints what it would delete and deletes nothing. Set it to `False` to actually tear down:

```bash
# then run notebooks/99_cleanup.ipynb with DRY_RUN = False
```

Check the console afterwards. A forgotten GPU endpoint is the single most expensive
mistake available here.

## Two things that look wrong and are not

**`numberOfDocumentsFailed: 2` on the knowledge base ingestion job.** The data source
indexes the whole governed S3 prefix, which includes the parquet files behind the two
Glue tables. Bedrock's S3 connector cannot text-index parquet, so those two documents
fail every run. Retrieval is unaffected: chat reads `product_descriptions.jsonl`, which
indexes fine. Narrowing the connector to that one file is a tracked improvement, not a
fix you need.

**Chat accuracy can look terrible on a first run if you skip the readiness wait.** A
completed ingestion job does not mean the vector index can answer. Notebook 05 probes
retrieval for a known product and waits for its record to come back before the governed
pass, printing how many probes it took. If that probe times out it says `INDEX NOT READY`
and continues, and chat answers are then recorded as misses. A 50% chat row with that
message above it is an index-readiness result, not an accuracy one. The
`Answers read from model output` row is what tells the two apart.

## Prerequisites for the AWS path

| Requirement | Why |
|---|---|
| A **SageMaker Unified Studio domain and project**, already created | Notebook 04 publishes the governed data product into them. The demo does not create a domain. |
| Run notebooks 04 and 05 **as the project role**, from SMUS JupyterLab | DataZone project membership is separate from IAM. An IAM administrator who is not a project member can create assets and still fail to subscribe, producing a partial publish. |
| **Bedrock model access** enabled in your region for the configured model | Default is `us.amazon.nova-lite-v1:0`; override with `DEMO_BEDROCK_MODEL_ID`. |
| Service quota for the **GPU instance type** | `ml.g4dn.12xlarge` by default; override with `DEMO_QWEN_INSTANCE`. |

There are **no default values** for the domain, project and bucket: they identify an
account, and this repo is published for you to run in your own. Copy `env.example.sh`,
fill in your three values, and source it before starting the kernel. An AWS-mode notebook
stops immediately and names any variable you missed.

If other people share your AWS account, set `DEMO_NAMESPACE` to something short and
personal. Every created name and S3 prefix moves with it. Without it the names are shared,
and the demo's own publish step deletes conflicting assets and rewrites conflicting Glue
table locations by design.

## The running example

AnyCompany runs three applications over the same product catalog, support tickets and
return policies:

| App | Pattern | Serving |
|---|---|---|
| Customer chat assistant | RAG | real-time inference |
| Ticket triage model | fine-tune | batch inference |
| Refund agent | tool use | agent (AgentCore) |

**The hinge.** A product's *return class* (`standard_30d` / `final_sale` /
`hazmat_no_ship` / `warranty_only`) lives inside its description text and determines
the correct triage queue and refund decision. Marketing rewrites 500 descriptions
(`v1 -> v2`); the app reading live data tracks it, the app trained on old data does not.
"What looks like a hallucination is a data architecture problem."

## Layout

```
reinvent_demo/           helper package -- all the logic; notebooks orchestrate
  config.py              modes, paths, scenario constants, cost model, AWS defaults
  source.py              THE single source of truth + the v1->v2 rewrite (the drift hinge)
  consumers.py           the three apps (RAG / fine-tune / tool use) + the grading contract
  costs.py               token + cost accounting and the three cost levers
  evidence.py            numeric + qualitative records -> the Beat-5 scoreboard
  scenario.py            orchestration (Phase 1 current state; Phase 2 governed)
  governed.py            the governed data product + the evaluation gate (local model)
  aws.py                 SMUS/DataZone + Glue + Lake Formation + S3 (the catalog side)
  bedrock.py             the three apps as real Bedrock Converse calls
  aws_run.py             aws-mode evaluation harness + answer-provenance reporting
  batch.py               Bedrock batch lever (cost-guarded)
  training.py            SageMaker fine-tune + Bedrock distillation levers (cost-guarded)
nbsrc/*.py               notebook SOURCES in percent format -- edit these
notebooks/*.ipynb        generated; upload to SMUS JupyterLab
build_notebooks.py       nbsrc/*.py -> notebooks/*.ipynb
run_local_tests.py       run the whole sequence locally in DEMO_MODE=local, then check it
local_checks.py          structural + scoreboard + notebook-sync assertions (no AWS needed)
requirements.txt         pandas, pyarrow, boto3
```

The `.py` sources are the source of truth and are directly runnable, so local testing
needs no Jupyter. Regenerate the notebooks after any edit:

```bash
python3 build_notebooks.py
```

**Generated state** lands in one of two directories, depending on how you ran things:

| Directory | Written when |
|---|---|
| `.demo_state/` | an `nbsrc` source is run directly, or a notebook runs inside SMUS |
| `.demo_state-local/` | running via `run_local_tests.py`, which sets `DEMO_STATE_DIR` |

Three top-level files worth knowing about:

```
demo_console.py          builds demos/demo_console.html from the evidence; renders, never computes
demo_feed.py             exports the evidence and demo moments the console reads
publish.py               stages this repo into a samples tree, and refuses if an identifier survives
```

Both are gitignored. Either can be deleted; everything in them is regenerated.

## Test locally in Kiro

From the repo root:

```bash
python3 -m pip install -r requirements.txt   # first time only
python3 run_local_tests.py
```

> **Running the notebooks instead of the scripts?** Install into the **kernel's**
> interpreter, not your shell's. A Jupyter kernel is frequently a different Python, so
> `pip install` in a terminal does not fix a notebook. In the first cell:
>
> ```python
> %pip install -r requirements.txt
> import sys; print(sys.executable)   # which interpreter is this kernel?
> ```
>
> Verified on pandas 2.3.3 and 3.0.5, which produce identical figures.

Runs the notebook sequence in `DEMO_MODE=local`, fails loudly on the first error, runs
`local_checks.py`, and prints the generated scoreboard. `--keep` reuses existing state
instead of clearing it.

**What `local_checks.py` guards** (49 checks, no credentials):

- Every Glue table's `LOCATION` matches where `source.write()` actually puts the parquet.
  These once disagreed, and because every AWS call still succeeded, two governed tables
  were published over an empty S3 prefix without anyone noticing.
- The headline scoreboard figures below. Overriding an input via env (`DEMO_SEED=1`) skips
  these with a printed reason; changing a default in `config.py` fails them.
- The committed `notebooks/*.ipynb` match `nbsrc/*.py`.

**Local mode is a rehearsal, not evidence.** The three apps are deterministic
rule-based stand-ins, not trained models, so no GPU or API is needed. Every record is
stamped `mode=local`, and the scoreboard labels itself a rehearsal artefact. What local
mode exercises for real: the shared-source data model, the drift mechanics, the
join-based triage evaluation, the cost accounting, and the whole evidence/scoreboard
pipeline.

## Notebook sequence

**Local rehearsal (no AWS):**

| Notebook | Talk beat | What it does |
|---|---|---|
| `00_current_state` | Opening + Beat 1 | three private copies, the marketing rewrite, "same product two answers", baseline scoreboard |
| `01_governed_solution` | §2-3 + Beats 2-3 | one governed data product, all three consumers subscribe, eval gate catches drift |
| `02_cost_levers` | §4 + Beat 4 | prompt caching, batch, distillation on the governed serving paths |
| `03_scoreboard` | Beat 5 | the before/after scoreboard, derived from executed records |

**AWS mode (real SMUS + Bedrock):**

| Notebook | What it does |
|---|---|
| `04_aws_setup_and_publish` | uploads the source to S3, creates 5 governed assets + 1 data product in SMUS, publishes, self-subscribes |
| `05_aws_consumers_and_drift` | runs the three apps against real backends, reproduces the drift, runs the evaluation gate, records a `mode=aws` before/after scoreboard |
| `06_aws_cost_levers_live` | Beat 4 live: measured prompt caching, a Bedrock batch job, and a SageMaker fine-tune / Bedrock distillation (batch + training gated) |
| `99_cleanup` | deletes everything notebooks 04 to 06 created (DRY_RUN by default) |

Notebook 05 runs the before/after comparison in four steps, and the order is the claim:

| Step | What happens |
|---|---|
| 7 | measure the current state: each app reads its own private copy |
| 7b | the evaluation gate scores every consumer against the proposed version and **holds** the rollout if any falls below the threshold |
| 7c | approve, and remediate what was flagged, recording per consumer what changed |
| 7d | measure the governed state on the version the approval handed it |

Step 7d stops if you skip 7c. A governed pass reading a snapshot wired up before the gate
ran would report a fix the gate did not cause.

The local sequence is verified end to end and its figures are asserted. The AWS
consumer/drift path is verified against live Bedrock.

## AWS mode — running it in SMUS

The demo is preconfigured for the live SMUS domain it targets (discovered read-only):

| Setting | Value |
|---|---|
| region | `us-west-2` |
| setting | where to find it |
|---|---|
| domain | the `dzd-...` id in your SageMaker Unified Studio URL |
| project | the project id inside that domain |
| bucket | the domain's resources bucket, named `...-<your-account-id>` |
| models | `us.amazon.nova-lite-v1:0` (chat/refund/triage), `us.amazon.nova-micro-v1:0` (distill student) |

```bash
python3 build_notebooks.py
# then upload this folder into SMUS JupyterLab and run notebooks/04 and 05 there,
# as the SMUS project role
```

Inside SMUS each notebook self-configures in its first cell — no shell exports needed.
`env.example.sh` is only for running the `nbsrc` sources as scripts from a shell; see
[RUNBOOK.md](./RUNBOOK.md).

**Run `04` and `99` as the SMUS project role, inside SMUS.** Creating assets, a data
product, and subscriptions needs DataZone project *membership*, which is separate from
IAM — admin credentials validate code shape but are not a project member. The identity
cell prints the caller ARN so you can confirm before anything mutates. `05` (inference
only) runs from anywhere with Bedrock access.

Cost guards (off by default): `DEMO_LAUNCH_TRAINING=1` to launch a real SageMaker
fine-tune, `DEMO_RUN_BATCH=1` to submit a Bedrock batch job. `DEMO_AWS_EVAL_SAMPLE`
(default 40) bounds the number of live Bedrock calls in `05`.

### What is real vs modelled in AWS mode

- **Real:** the governed data product in SMUS (S3 + Glue tables + SageMaker Catalog
  assets + data product + publish + subscription); the three consumers as Bedrock
  Converse calls with measured token usage; the drift (same model, stale vs live
  description snapshot).
- **Real (Beat 4, notebook 06):** prompt caching is measured live (real
  `cacheWrite`/`cacheRead` tokens); the Bedrock **batch** job and the SageMaker
  **fine-tune** / Bedrock **distillation** are built for real and submitted when their
  cost guard is set (`DEMO_RUN_BATCH`, `DEMO_LAUNCH_TRAINING`) — otherwise they print an
  exact plan and the projected saving, changing nothing.
- **Modelled:** for the eval gate the triage app is served in instruction form so the
  gate runs without a GPU, with staleness carried in the data exactly as it would be in
  weights.
- **Measured honestly:** every graded answer is read from the model's own output. An
  answer that cannot be parsed is counted as a **miss**, never filled in from the expected
  value, and notebook `05` reports the share of answers actually read from model output —
  so a run where the model contributed little is visible rather than silent.
- **Not measured:** the distillation lever is a per-token price ratio only. There is no
  quality comparison between teacher and student yet, which is the weakest link between
  the cost argument and the governance argument.

## Re-publishing this sample

`publish.py` stages the repo into a samples tree. It copies an explicit file list rather
than a directory, so a new file ships deliberately, and it greps the staged result for
anything shaped like an AWS account, a DataZone domain or a project id, failing with the
file and line:

```bash
python3 publish.py --check                       # report, copy nothing
python3 publish.py --to ../path/to/samples/dir
```

Run it after rebuilding `demos/demo_console.html` with `--redact`, which is what makes
that file publishable.

## Scoreboard (local, illustrative — the Beat-5 slide)

| Metric | Current (fragmented) | Governed (single source) |
|---|---|---|
| Triage accuracy on rewritten products | 0% | 100% |
| Triage queue accuracy (overall) | 84.3% | 99.4% |
| Chat accuracy on rewritten products | 100% | 100% |
| Refund decision accuracy | 64.8% | 100% |
| Refunds wrongly approved | 398 | 0 |
| Cross-app answer consistency (affected) | 12.1% | 100% |
| Time to detect drift | 4,320 min (customer escalation) | 8 min (eval gate) |
| Token volume per day | 1,594,500 | 1,372,500 |
| Serving cost per day | $6.77 | $4.20 (−38%) |
| Prompt cache hit ratio (chat) | – | 90% |
| Duplicated copies of the source | 3 | 1 |

The overall triage number still looks healthy in the current column, which is precisely
why the drift stays quiet until a customer finds it. The governed column is what one
versioned source + an evaluation gate + cost levers deliver.

These figures are deterministic on seed `20261203` and asserted by `local_checks.py`, so a
change that moves them fails the test run. They come from rule-based stand-ins and
illustrative unit costs: they are for the narrative, not a benchmark.
