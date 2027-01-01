# DeepEval for Triagen PR reviews

Run these commands from `server/` in PowerShell. The suite uses the real review agents
and a separate OpenAI judge, `gpt-5.4-mini-2026-03-17`. It calls the orchestrator directly
with synthetic diffs. It needs no GitHub, Redis, PostgreSQL or Langfuse connection.

## 1. Review the code and inputs

The test dependency group pins DeepEval 4.3.7. On Windows it also installs the
`portalocker[win32]` extra for shared file locks. The commands below use the locked
environment. Ordinary pytest runs skip the evaluation module.

~~~powershell
uv sync --locked --group evals
uv run --locked --group evals python -m tests.evals.dataset prepare
~~~

The [reviewed dataset](.dataset.json) is ready for comparison runs. Skip generation and
freezing when reusing it. Preparation writes 40 synthetic PR contexts to `tests/evals/generated/contexts.json`.
It makes no model calls. Review these files before going further.

- `snapshots.py` defines 12 pairs of defective and corrected changes, eight changes with
  multiple issues, four team convention cases and four partial patches.
- `dataset.py` constructs the PRs, reads the agent instructions and validates the references.
- `test_review.py` traces the pipeline and runs standalone agents on selected cases.
- `metrics.py` matches findings to issues, checks locations and evaluates actionability.
- `run.py` controls generation and the baseline. `report.py` summarizes the SQLite results.

## 2. Generate and review the reference dataset

Generation and the baseline each use paid OpenAI calls. Set `OPENAI_API_KEY` in the
environment or in `server/.env`. The runner passes the key to the test process separately
because `tests/conftest.py` sets a mock key for ordinary tests. Keep Confident AI credentials
out of the evaluation environment. The runner disables DeepEval telemetry and hosted reporting.

~~~powershell
uv run --locked --group evals python -m tests.evals.run generate
~~~

This invokes `deepeval generate --method contexts --variation single-turn` using
`gpt-5.4-mini`, with one
candidate per PR. It saves the raw output in `tests/evals/generated/candidates.json` and binds
each candidate to its original diff in `tests/evals/generated/review.json`. The generator may rephrase a
request, so the actual agent input always comes from the original PR snapshot.

Open `tests/evals/generated/review.json` and check each `expected_output` against the diff,
description and team rule. Correct any unsupported assumptions or malformed labels.
Keep the case ID and input intact. Each reference contains:

- `required_agents` lists the specialists that should review the PR, even on clean changes.
  Use `security`, `style`, `test_coverage`, or `codebase_context`. A team rule requires
  Codebase Context. Triage and the Aggregator always run.
- `issues` lists distinct, supported issues. Each needs `agent`, `title`, `evidence`,
  `severity`, `file_path`, `start_line` and `end_line`. Use right-side patch lines or
  two nulls for a summary-only issue. For a PR-wide summary issue, `file_path` can also
  be null. Use an empty list for a clean PR.

For each pair, check that the corrected version resolves the original issue. Check that
each specialist has a positive case and a case with no issues in its own scope.
A corrected change can still need tests. For partial patches, flag only
problems that the visible lines establish. Then freeze the reviewed dataset.

~~~powershell
uv run --locked --group evals python -m tests.evals.dataset freeze
~~~

This creates `tests/evals/.dataset.json` for DeepEval's `EvaluationDataset`. It checks
case IDs, source integrity, required routes, coverage and inline ranges. Review and commit
the frozen dataset for repeatable runs. To revise it, move the prior file before freezing
again. The generator and freeze steps protect existing review files from overwrites.

## 3. Run one baseline when ready

~~~powershell
uv run --locked --group evals python -m tests.evals.run baseline
~~~

This explicitly enables the suite and invokes `deepeval test run tests/evals/test_review.py`.
It runs all 40 PRs through the real pipeline, then each specialist on one positive and one
case with no expected findings for that specialist. It tests the Aggregator on the combined
changes and clean cases using fixed
candidate findings, including duplicates and a generic suggestion. The baseline leaves
agent prompts and routing intact.

The runner saves the SQLite database in `tests/evals/results/deepeval.db` and a readable
summary in `tests/evals/results/baseline-<run-id>.md`. Generated files and results are
ignored by Git. The trace metadata includes the dataset hash, commit and model names.

The runner compares saved traces with the entire test plan and returns a nonzero status
if any tests are missing or incomplete. Replace `$runId` with the original incomplete
run ID. Baseline 1 and candidate 3 already have complete reports.

~~~powershell
uv run --locked --group evals python -m tests.evals.run resume $runId
~~~

This makes paid calls only for incomplete tests. It keeps the original SQLite run and
stores retries as separate runs linked to it. The summary combines completed results
once per test ID. Use the same dataset and Git commit as the original run.

If a judge returns invalid verdicts, the scorer requests one correction. The report can
recover exact reference matches from saved findings and include reviewed verdicts from
`results/baseline-<run-id>-reviews.json`, keyed by trace UUID. It identifies these
recoveries separately and preserves the original DeepEval errors in SQLite.

## 4. Compare candidates and check the holdout

Baseline 1 and candidate 3 used the same dataset, model settings and judge snapshot.
Candidate 3 includes both routing and prompt changes. See the [comparison](../../../README.md#deepeval-results).
For a separate measure of routing alone, run commit `1c02d37` with the same evaluation suite.
The report lists recommended routes, minimum routes, added routes and actual dispatch,
including missed and extra routes by specialist. Compare per-case recall and unsupported
findings, including the six clean PRs. DeepEval's cost covers metric calls.

Candidate 3 took 886.8 seconds and recorded $0.1483 in metric costs. DeepEval scored
59 tests directly. Three final reviews required manual verdicts after judge errors.
The local report includes all 62 tests and preserves the original errors in SQLite.
Style produced 14 unsupported findings, down from 26. Security ran on 36 PRs, up from
five, and produced six unsupported findings. Final reviews flagged five clean PRs.

The separate [holdout](holdout.json) remains unrun. It contains 24 locally reviewed PRs,
including eight clean cases. It includes mixed changes, test-only changes, partial patches, team rules and
security changes past the first 50 filenames. Keep these cases out of prompts.
Run this command only after selecting the candidate. Use the same holdout and model
settings for the original version and the candidate. This uses paid model calls.

~~~powershell
uv run --locked --group evals python -m tests.evals.run holdout
~~~

For an incomplete holdout, use `python -m tests.evals.run resume <run-id> --holdout`
in the same environment. Each run has its own report. Check that the dataset hash
matches before comparing results.

## 5. Interpret the results

- **Recall** counts distinct matched issues over expected issues. A repeated finding
  cannot earn extra credit. Clean cases get a separate score for returning no findings.
- **False positives** count unsupported findings. Inspect uncertain and additional supported
  findings separately before correcting the reference labels.
- **Actionability** uses G-Eval on nonempty reviews to score the evidence, consequence and
  specific next step. The report averages the case scores and shows the number of cases.
- **Routing** checks Triage recommendations, including the `tests` alias. The report
  records actual dispatch, skipped specialists and failed specialists separately.
- **Aggregation** checks retention, duplicates, severity and priority. Compare standalone
  results with the final review and specialist traces to identify lost findings.

The zero thresholds let DeepEval record every numeric result during the baseline.
Use the report's counts and judge explanations for quality assessment. DeepEval's
pass rate only indicates that measurements completed. Inspect `traces`, `spans` and
`metric_data` in SQLite for individual decisions and errors.
