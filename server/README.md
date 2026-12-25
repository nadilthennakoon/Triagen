# PullSense Server

Backend API and worker service for PullSense AI-powered PR Review Platform.

## Langfuse review tracing

Tracing starts off. To test it, set `LANGFUSE_TRACING_ENABLED=true`, `LANGFUSE_PUBLIC_KEY`,
`LANGFUSE_SECRET_KEY`, and `LANGFUSE_BASE_URL` in the worker environment. Use credentials for
your chosen Langfuse project and region. Run the API and a separate Celery worker with the
`reviews` queue enabled, then open an approved test PR and look up its `review_id` in the
`pr-review` trace input. The worker reuses the review ID in its logs. The root's
`queue_age_ms` measures the time from publication to the database claim. The root duration
measures worker execution from that claim through the outcome commit.

Inspect the GitHub context fetch, PostgreSQL memory retrieval, triage, parallel agent
observations, model generations, aggregation, and the actual GitHub posting attempt. The
PostgreSQL review detail has the readable findings and summary. Langfuse production traces
carry structural details and token usage. Pricing is estimated only for recognized model
names. The Pinecone and embedding hooks appear when called inside an active trace. Current
PR reviews use PostgreSQL memory and do not run a Pinecone search.

An automatic review is claimed once for its delivery. If broker publication fails, redeliver
the signed webhook using the original GitHub delivery ID. If a worker dies after it claims
the review, check GitHub for an existing review before using Triagen's re-review action. A
fresh re-review has its own review ID. Graceful worker shutdown drains the SDK buffers when
the process has sufficient time. A forced shutdown can leave a partial trace.

### Human review usefulness

In Langfuse, create a categorical score config named `review_usefulness` with values
`useful`, `partly_useful`, and `not_useful`. Create an annotation queue with that config and
add completed `pr-review` traces. Reviewers with access to both systems can use the trace's
review ID to open the Triagen review and inspect the underlying findings.

- `useful` means the review provides supported, actionable guidance for the PR.
- `partly_useful` means the review contains useful guidance with important gaps or noise.
- `not_useful` means the review misses the important issue or the advice is misleading.

Record a brief reason without copying private code, credentials, or personal information into
the annotation. The automated scores cover output validity, triage routing, finding locations,
and completion. Reviewers assess correctness and usefulness independently.

### Run the offline experiment

1. Review the six examples and expected labels in `evals/pr_review_v1.json`. In a separate
   nonproduction Langfuse project, create `triagen-pr-review-v1` and add those items with their
   `input`, `expected_output`, and `metadata` objects. Keep each `metadata.case` unchanged.
   Record the dataset's UTC version timestamp. The runner checks the hosted inputs and labels
   against the checked-in fixtures before it calls a model.
2. From `server/`, set `APP_ENV=development`, configure the nonproduction Langfuse credentials
   with tracing enabled, and set the OpenAI key. Use the actual dataset timestamp and commit
   in the following command.

   ```text
   uv run python scripts/run_review_experiment.py --label baseline --commit <git-commit> --dataset-version <dataset-version-UTC>
   ```

3. Inspect the run in Langfuse. `expected_finding_anchor_recall` shows whether the output located
   the labeled lines. `clean_pr_has_no_findings` detects unnecessary findings on clean examples.
   Repeat with a candidate prompt or model and the same dataset version. Compare case by case,
   including readable outputs, routing, token usage, and latency. Each run uses paid OpenAI
   calls and executes only the orchestrator. GitHub posting and live data access stay outside
   the experiment. An LLM judge can be evaluated offline later against reviewed labels.

### Cloud Run rollout

Deploy the compatible worker and drain old workers and queued messages before switching the
producer. The optional Terraform `langfuse` object accepts `base_url`, `public_key_secret`, and
`secret_key_secret`. Supply Secret Manager references and provision their versions separately.
Confirm that the worker service account can access those secrets and that the worker can reach
the chosen Langfuse endpoint while processing background work.

Enable staging first and inspect a successful trace, an error path, and the exported fields.
Confirm the region, project access, and retention in Langfuse before enabling production.
Use separate projects for experiments and production. To disable production tracing, remove
the optional Terraform object and redeploy the worker.
