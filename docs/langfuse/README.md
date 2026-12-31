# Triagen Langfuse tracing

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

Local PR traces export IDs, counts, line coordinates, status, and usage. Prompts, model responses, and source text stay in the review pipeline. The PR review currently reads team memory from PostgreSQL. Pinecone spans appear when a vector lookup runs inside an active trace. [Backend configuration and rollout](../../server/README.md)

## Agent observations

The triage observation records the classification, risk score, and recommended agents. Specialist and aggregator observations record finding counts, file positions, severity, and line ranges. The aggregator also records counts for duplicate findings and inline locations. The root observation records the review status and duration.
