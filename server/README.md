# PullSense Server

Backend API and worker service for PullSense AI-powered PR Review Platform.

## Agent routing and evaluation

The [routing policy](src/server/domains/agents/routing.py) checks every changed file.
The [orchestrator](src/server/domains/agents/orchestrator.py) combines the required
specialists with Triage's recommendations. A documentation-only change can have an
empty specialist list. Team memory or retrieved context adds Codebase Context.

In the latest DeepEval comparison, Triage recommended all 120 required routes across
40 synthetic PRs, up from 39. Final reviews caught 56 of 62 expected issues, up from 26.
Unsupported findings fell from 33 to 30. See the [results](../README.md#deepeval-results)
and the [evaluation guide](tests/evals/README.md) for the test setup and paid run commands.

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

### Cloud Run rollout

Deploy the compatible worker and drain old workers and queued messages before switching the
producer. The optional Terraform `langfuse` object accepts `base_url`, `public_key_secret`, and
`secret_key_secret`. Supply Secret Manager references and provision their versions separately.
Confirm that the worker service account can access those secrets and that the worker can reach
the chosen Langfuse endpoint while processing background work.

Enable staging first and inspect a successful trace, an error path, and the exported fields.
Confirm the region, project access, and retention in Langfuse before enabling production.
To disable production tracing, remove the optional Terraform object and redeploy the worker.
