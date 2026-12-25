# Triagen Langfuse evaluation notes

On December 16, 2026, the latest synthetic experiment matched **4 of 4 expected finding locations** and returned **zero findings on both clean fixtures**. The latest local review of AgroVision PR #5 also posted four valid inline comments. A manual review found that only one of those four comments pointed to a supported gap in the PR. The two results show why Triagen measures both comment placement and finding quality. [Latest six-fixture experiment](https://cloud.langfuse.com/project/cmxpdloi000q7ad0jldms8ihz/experiments/results?baseline=942809df8f449c2a) · [Latest PR trace](https://cloud.langfuse.com/project/cmxpdloi000q7ad0jldms8ihz/traces/a7af22e6499f6b592ffe814ba6239570)

## How a review reaches Langfuse

```mermaid
flowchart LR
    A[GitHub webhook] --> B[FastAPI]
    B --> C[Redis-backed Celery queue]
    C --> D[Worker starts the review trace]
    D --> E[Fetch PR diff and PostgreSQL team memory]
    E --> F[Triage and parallel specialist agents]
    F --> G[Aggregate findings and check inline locations]
    G --> H[Post GitHub review and save outcome]
```

One **trace** represents a review. Each step is an **observation**, and each model call is a **generation** with a model name, timing, and token usage. FastAPI and Celery share a run ID, so the webhook can return quickly while the worker records the rest of the review. A repeated automatic delivery reuses that run ID. An intentional re-review receives a fresh ID.

Local PR traces export IDs, counts, line coordinates, status, and usage. Prompts, model responses, and source text stay in the review pipeline. The hosted experiment retains readable inputs and outputs for the six approved synthetic fixtures. The PR review currently reads team memory from PostgreSQL. Pinecone spans appear when a vector lookup runs inside an active trace. [Backend configuration and rollout](../../server/README.md)

## What the metrics measure

| Metric | What it checks |
| --- | --- |
| `agent_output_valid` | A returned agent response has the required structure and supported values. |
| `triage_route_valid` | Triage recommends agent names the worker understands. |
| `finding_anchors_valid` | The proposed inline locations are valid for this PR diff where the patch provides enough evidence. |
| `review_completed` | The review reached GitHub and Triagen committed its successful outcome. |
| `expected_finding_anchor_recall` | A finding starts on an approved file and line range from the labeled fixture. The score checks the location. A reviewer still checks the finding's reasoning. |
| `clean_pr_has_no_findings` | A fixture labeled clean produced an empty findings list. |

A **finding anchor** is the file and line or line range where GitHub attaches an inline comment. Triagen uses the new-file line numbers from the PR patch. Each line in a proposed range must be present on the right side of that patch. Findings without a verified location can appear in the review summary.

## Six-fixture experiments

The experiments used the same approved dataset snapshot, `2026-12-16T01:37:33.385510+00:00`, with `gpt-4o-mini` for triage and specialists and `gpt-4o` for aggregation. Four fixtures have a labeled location. Two fixtures should return zero findings. The runner checks that the hosted inputs and expected results match the checked-in fixture file before making model calls. [Hosted dataset](https://cloud.langfuse.com/project/cmxpdloi000q7ad0jldms8ihz/datasets/cmxpdma7209xjad0k1182yocn/items) · [Fixture file](../../server/evals/pr_review_v1.json)

| Run | Expected locations matched | Clean fixtures with zero findings | Findings with valid inline locations |
| --- | ---: | ---: | ---: |
| [Original baseline](https://cloud.langfuse.com/project/cmxpdloi000q7ad0jldms8ihz/experiments/results?baseline=657c5bac66a33013) | 1 of 4 | 1 of 2 | 6 of 6 |
| [Verified line selection](https://cloud.langfuse.com/project/cmxpdloi000q7ad0jldms8ihz/experiments/results?baseline=3ef9af2671e05914) | 2 of 4 | 2 of 2 | 5 of 5 |
| [Finding prompts revised](https://cloud.langfuse.com/project/cmxpdloi000q7ad0jldms8ihz/experiments/results?baseline=53ef82e98bd0143d) | 2 of 4 | 2 of 2 | 6 of 6 |
| [Replacement ranges narrowed](https://cloud.langfuse.com/project/cmxpdloi000q7ad0jldms8ihz/experiments/results?baseline=98a2b98e91dd2c11) | 4 of 4 | 1 of 2 | 6 of 6 |
| [Documentation filter added](https://cloud.langfuse.com/project/cmxpdloi000q7ad0jldms8ihz/experiments/results?baseline=942809df8f449c2a) | 4 of 4 | 2 of 2 | 4 of 4 |

- **Style.** The earlier finding correctly identified a complex return expression, but its replacement started on the unchanged function declaration. The score checks the start line, so a range of lines 1–2 missed the expected line 2. Triagen now trims replacement lines that exactly match the surrounding patch text. The finding moved to line 2, and the suggested replacement kept its indentation.
- **Overlapping findings.** The earlier review focused on naming and missed that `configured_size or 10` replaces an explicit zero. The Style prompt now asks the agent to check boundary behavior before proposing cosmetic changes. The range check then narrowed the resulting finding to line 2.
- **Clean docstring.** Triage recommended no specialists, and the fallback still ran the Style agent. It proposed expanding an accurate one-line docstring with placeholder examples. The Style and Aggregator prompts now require a concrete documentation error or a misleading omission. The next run returned an empty findings list for this fixture.

Each result is one run on a small, fixed dataset. The runs used local working-tree changes. Langfuse records the checked-out base commit and the label identifies the change being tested. Check the actual findings alongside the scores when comparing future runs. A line match can occur even when the comment describes a different issue.

## Local verification on AgroVision PR #5

The local API accepted signed test deliveries, the Celery worker ran the pipeline, and Triagen posted the resulting reviews to the same PR commit. The first trace recorded 19 observations, six model calls, and 14,077 tokens. [Initial live trace](https://cloud.langfuse.com/project/cmxpdloi000q7ad0jldms8ihz/traces/1476e0f9e9bd8badf7ca2a15e03fc848)

| Review | Valid inline locations | Observation |
| --- | ---: | --- |
| [Initial review](https://github.com/IT24102821/AgroVision/pull/5#pullrequestreview-6364941758) | 4 of 7 | Two findings pointed to `backend/app/main.py:65` and one to `backend/tests/test_api.py:81`. Both locations fell between diff hunks. |
| [Line-selection rerun](https://github.com/IT24102821/AgroVision/pull/5#pullrequestreview-6365065121) | 4 of 4 | Langfuse confirmed zero invalid or unverifiable locations, and GitHub showed four inline comments. |
| [Latest prompt rerun](https://github.com/IT24102821/AgroVision/pull/5#pullrequestreview-6365377985) | 4 of 4 | The review completed and the anchor check passed. A manual audit found one supported coverage gap. |

The latest review correctly suggested testing the upload timeout. The code handles a timeout with HTTP 408, and the reviewed test file lacks a case for it. Two other findings repeated work the PR already did. It handles a missing `Content-Type` with HTTP 415, and its health endpoint test asserts the `x-request-id` header. The fourth finding proposed moving a nested helper without showing a concrete problem. Langfuse recorded zero exact duplicates, which measures repeated content rather than whether each comment adds value. [Latest trace](https://cloud.langfuse.com/project/cmxpdloi000q7ad0jldms8ihz/traces/a7af22e6499f6b592ffe814ba6239570) · [Reviewed PR diff](https://github.com/IT24102821/AgroVision/pull/5/files)

## Reproduce the experiment

From `server/`, use an OpenAI key and credentials for a nonproduction Langfuse project that contains the approved dataset. Enable tracing in `server/.env` using the [backend setup instructions](../../server/README.md). In PowerShell, run the following command with a label that describes the change under evaluation.

```powershell
$commit = git rev-parse HEAD
uv run python scripts/run_review_experiment.py --label candidate --commit $commit --dataset-version 2026-12-16T01:37:33.385510+00:00
```

The run uses paid model calls. It invokes the review orchestrator against the fixed snapshots and saves item scores in Langfuse. Compare runs by opening each failed case and tracing it from triage through the selected specialist and Aggregator. For a real PR, use the final trace and the posted GitHub review together to check whether each finding is supported and actionable.
