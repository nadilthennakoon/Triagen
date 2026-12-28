# Triagen

**Autonomous AI-Powered Pull Request Reviews & Triage**

Triagen is a multi-tenant GitHub Pull Request review platform that automates first-pass code reviews using a specialized multi-agent AI pipeline powered by **OpenAI** (`gpt-4o-mini` / `gpt-4o`). It combines fast parallel code analysis, on-demand codebase RAG via Pinecone (`text-embedding-3-small`), persistent organization/repository/developer memory, and real-time progress streaming to deliver actionable inline review comments directly on GitHub.

---

## Table of Contents

- [How It Works](#how-it-works)
- [System Architecture](#system-architecture)
- [Multi-Agent Review Pipeline](#multi-agent-review-pipeline)
- [Codebase Context (RAG) & Memory](#codebase-context-rag--memory)
- [Key Capabilities](#key-capabilities)
- [Tech Stack](#tech-stack)
- [Repository Structure](#repository-structure)
- [Getting Started](#getting-started)
- [API Overview](#api-overview)
- [Evaluation & Langfuse Tracing](#evaluation--langfuse-tracing)
- [Development Roadmap](#development-roadmap)
- [License](#license)

---

## How It Works

When a developer opens or updates a Pull Request on GitHub, Triagen runs an automated end-to-end review pipeline without blocking the webhook response:

1. **Webhook Ingestion** — GitHub sends a `pull_request` event to the FastAPI backend, which validates the `HMAC-SHA256` signature, stores the raw audit event in PostgreSQL, enqueues a Celery task, and returns `202 Accepted` in under 100ms.
2. **Triage & Agent Routing** — A Celery worker fetches the PR diff and repository configuration, then invokes the **Triage Agent** to classify the PR's size, risk, and which review agents should run.
3. **Parallel Specialist Review** — Enabled specialist agents (**Security**, **Style**, **Test Coverage**) inspect the diff concurrently.
4. **Context Enrichment (RAG & Memory)** — The **Codebase Context Agent** indexes changed and related files on-demand into Pinecone and queries team/repo conventions so findings match your actual codebase.
5. **Synthesis & Posting** — The **Aggregator Agent** de-duplicates, prioritizes, and formats findings into a structured summary plus inline line-by-line comments posted back to the GitHub PR.
6. **Live Dashboard Updates** — Progress events flow over Redis Pub/Sub and Server-Sent Events (SSE) to the Next.js dashboard in real time.

<p align="center">
  <img src="assets/images/high-level-workflow-diagram.png" alt="Triagen High-Level Workflow" width="420" />
</p>

---

## System Architecture

<p align="center">
  <img src="assets/images/arctecture-overview-diagram.png" alt="Triagen Architecture Overview" width="760" />
</p>

Triagen is structured as a monorepo deployed to **Google Cloud Run** (with **Docker Compose** for local development):

- **Frontend (`client/`)**: Next.js App Router (Server Components by default), Clerk authentication, Tailwind CSS v4, shadcn/ui, TanStack Query, and Zustand.
- **Backend API (`server/`)**: Domain-driven FastAPI service exposing versioned `/api/v1/` REST routes, SSE review progress streams, Clerk JWT verification, and GitHub/Clerk webhook endpoints.
- **Async Workers (`server/`)**: Celery workers backed by Redis queues (`reviews`, `reviews-priority`, `indexing`, `sync`, `cleanup`) executing the OpenAI multi-agent pipeline with exponential backoff retries and a dead-letter queue (DLQ).
- **Data & Vector Layer**:
  - **PostgreSQL 16** (Docker `postgres` locally / Cloud SQL in GCP) via async SQLAlchemy 2.0 & Alembic for multi-tenant data, reviews, findings, telemetry, and persistent memories.
  - **Redis 7** (Memorystore) for Celery brokering, caching, Pub/Sub streaming, temporary session memory, and per-org rate limiting.
  - **Pinecone Serverless** for on-demand per-repository code embeddings (`text-embedding-3-small`).
- **Infrastructure (`infrastructure/`)**: Terraform modules for GCP Cloud Run, Cloud SQL, Memorystore, Secret Manager, Artifact Registry, VPC Connector, and IAM.

---

## Multi-Agent Review Pipeline

Triagen uses a hybrid selection model (repository settings + dynamic triage) and splits model tiers for speed and cost efficiency:

| Agent | Model | Role |
|---|---|---|
| **Triage Agent** | `gpt-4o-mini` | Classifies PR size, type, and risk level; decides whether to skip, run a lightweight pass, or trigger full review. |
| **Security Agent** | `gpt-4o-mini` | Scans for OWASP Top 10 patterns, injection risks, exposed secrets, and risky dependency changes. |
| **Style Agent** | `gpt-4o-mini` | Reviews naming conventions, formatting, and repository linting/style standards. |
| **Test Coverage Agent** | `gpt-4o-mini` | Evaluates test-to-code ratio and identifies missing unit/edge-case tests. |
| **Codebase Context Agent** | `gpt-4o-mini` | Embeds changed & related files into Pinecone and enriches findings using repository, organization, and developer memory. |
| **Aggregator Agent** | `gpt-4o` | Synthesizes all agent outputs, removes duplicates, ranks severity (`critical`, `warning`, `suggestion`, `info`), and generates the final PR review. |

> **Extensible by design**: New agents only require a class implementing the base agent interface, a markdown prompt in `domains/agents/prompts/`, and registration in `AGENT_CONFIGS`. Extensibility hooks are also reserved for future **Duplication Detection** and **Architecture Consistency** agents.

---

## Codebase Context (RAG) & Memory

### On-Demand Per-PR RAG
Instead of continuously indexing entire repositories, Triagen indexes only what is relevant when a PR is opened:
- Fetches changed files alongside import targets, directory siblings, related test files, and package configs.
- Chunks code by function/class, embeds with `text-embedding-3-small`, and upserts to Pinecone under isolated `{org_id}/{repo_id}` namespaces.
- Queries top-K semantic matches during review and optionally cleans up PR-scoped vectors afterward.

### Multi-Tier Memory

| Memory Tier | Storage | Purpose | Example |
|---|---|---|---|
| **Temporary** | Redis (1h TTL) | Intermediate agent outputs per review session | Triage classification & partial findings |
| **Developer** | PostgreSQL (`developer_memories`) | Individual preferences & recurring feedback | *"Prefers functional style"* |
| **Repository** | PostgreSQL (`repo_memories`) | Repo architecture, conventions, and tech debt | *"Uses hexagonal architecture; auth lives in `/src/auth/`"* |
| **Organization** | PostgreSQL (`org_memories`) | Org-wide engineering policies & compliance | *"All public APIs must include OpenAPI docs"* |

---

## Key Capabilities

- **Inline GitHub PR Reviews**: Posts non-blocking (`COMMENT`) reviews with line-level annotations and severity-grouped summaries.
- **Multi-Tenant Isolation**: Strict `organization_id` row-level scoping across database tables, Pinecone namespaces, and API queries.
- **Resilient Execution**: Redis token-bucket rate limiting (default 100 reviews/hr per org), circuit breaker for GitHub API calls, idempotent webhook deduplication via `delivery_id`, and DLQ handling.
- **Role-Based Access Control**: Clerk organization roles (`admin`, `member`) paired with repository-level permissions.
- **Observability**: Structured JSON logs (`structlog`) with PII scrubbing, per-agent token/latency telemetry (`review_agent_runs`), and health/readiness probes (`/health`, `/ready`).

---

## Tech Stack

| Layer | Technologies |
|---|---|
| **Frontend** | Next.js (App Router, RSC), React 19, TypeScript, Tailwind CSS v4, shadcn/ui, TanStack Query, Zustand, Clerk |
| **Backend** | Python 3.13+, FastAPI, Pydantic Settings, SQLAlchemy 2.0 (async), Alembic, `uv`, `structlog` |
| **AI & RAG** | OpenAI (`gpt-4o-mini`, `gpt-4o`, `text-embedding-3-small`), Pinecone Serverless |
| **Workers & Cache** | Celery 5, Redis 7 |
| **Database** | PostgreSQL 16 (`asyncpg`) |
| **Testing & Quality** | `pytest`, `ruff`, `mypy`, ESLint, Playwright |
| **Infra & CI/CD** | Docker, Docker Compose, Terraform, Google Cloud Platform (Cloud Run, Cloud SQL, Memorystore, Secret Manager), GitHub Actions |

---

## Repository Structure

```text
Triagen/
├── client/                     # Next.js frontend (App Router, dashboard, Playwright E2E)
├── server/                     # FastAPI backend, Celery workers, ADK agents, Alembic migrations
│   ├── src/server/
│   │   ├── domains/            # auth, webhooks, repositories, reviews, agents, memory, analytics, github
│   │   ├── infrastructure/     # database, redis, pinecone, celery_app, sse, rate_limiter, logging
│   │   └── workers/            # Celery task definitions
│   ├── migrations/             # Alembic database migrations
│   └── tests/                  # Unit & integration tests
├── infrastructure/
│   └── terraform/              # GCP modules & staging/production environments
├── scripts/                    # Setup, OpenAPI client generation, and DB seed scripts
├── assets/
│   ├── docs/implementation_plan.md
│   └── images/                 # Architecture & workflow diagrams
├── .github/workflows/          # CI and deployment workflows
├── docker-compose.yml          # Local stack (Redis, API, Celery Worker, Next.js Client)
├── Makefile                    # Common dev, lint, test, migration, and Terraform commands
└── LICENSE                     # MIT License
```

---

## Getting Started

### Prerequisites

- **Python 3.13+** and [`uv`](https://docs.astral.sh/uv/)
- **Node.js 20+** and `npm`
- **Docker & Docker Compose** (runs **PostgreSQL 16** and **Redis 7** locally — no manual DB install required)
- Accounts/keys for **Clerk**, a **GitHub App**, **OpenAI**, and **Pinecone**

### 1. Clone & Install Dependencies

```bash
git clone <your-repo-url>
cd Triagen
make install
```

### 2. Configure Environment Variables

Copy the backend example file and fill in your credentials:

```bash
cp server/.env.example server/.env
```

Create `client/.env.local` with your Clerk and API settings:

```bash
NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY=pk_test_...
NEXT_PUBLIC_CLERK_SIGN_IN_URL=/sign-in
NEXT_PUBLIC_CLERK_SIGN_UP_URL=/sign-up
NEXT_PUBLIC_API_URL=http://localhost:8000
CLERK_SECRET_KEY=sk_test_...
```

> Refer to [`server/.env.example`](server/.env.example) and [Section 13 of the Implementation Plan](assets/docs/implementation_plan.md#13-configuration-environment-variables) for the full list of variables.

### 3. Run Database Migrations

```bash
make db-migrate
```

### 4. Start the Stack

**Option A — Docker Compose (recommended):**

```bash
make dev
```

**Option B — Run services individually:**

```bash
# Terminal 1: FastAPI backend (http://localhost:8000)
make dev-server

# Terminal 2: Celery worker
make dev-worker

# Terminal 3: Next.js frontend (http://localhost:3000)
make dev-client
```

*(Optional)* Seed demo review data once the API is running:

```bash
make seed-demo
```

### Useful Development Commands

| Command | Description |
|---|---|
| `make lint` | Run `ruff` (backend) and ESLint + `tsc --noEmit` (frontend) |
| `make format` | Auto-fix and format backend Python code with `ruff` |
| `make test` | Run backend `pytest` suite |
| `make test-coverage` | Run backend tests with coverage report |
| `make test-e2e` | Run Playwright E2E tests |
| `make openapi-sync` | Regenerate TypeScript API client from OpenAPI schema |
| `make tf-plan` / `make tf-apply` | Plan or apply GCP Terraform infrastructure |

---

## API Overview

All application endpoints are versioned under `/api/v1/`:

- **Users & Auth**: `/api/v1/users/me`, `/api/v1/users/me/organizations`
- **Webhooks**: `POST /api/v1/webhooks/github` (HMAC-SHA256), `POST /api/v1/webhooks/clerk` (Svix)
- **Organizations**: `/api/v1/organizations/:org_id`, members & settings
- **Repositories**: `/api/v1/organizations/:org_id/repositories` and per-repo agent `/config`
- **Pull Requests & Reviews**: `/pull-requests`, `/reviews/:review_id`, `/re-review`, and `/stream` (SSE)
- **Memory**: Org, repository, and developer memory endpoints
- **Analytics**: `/analytics/overview`, `/reviews`, `/agents`, `/developers`
- **GitHub App**: `/api/v1/github/install-url`, `/repositories`, `/repositories/connect`
- **Health**: `GET /health`, `GET /ready`

---

## Evaluation & Langfuse Tracing

Triagen tracks both **review pipeline telemetry** and **automated evaluation experiments** with **Langfuse**. On December 16, 2026, the latest synthetic experiment matched **4 of 4 expected finding locations** and returned **zero findings on both clean fixtures**, while a live local verification against AgroVision PR #5 posted **4 of 4 valid inline comments** (with manual review confirming 1 of the 4 identified a supported coverage gap—demonstrating why Triagen evaluates both comment placement and finding quality).

### How a Review Reaches Langfuse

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

Each review maps to a single Langfuse **trace**, where pipeline stages are **observations** and each LLM call is a **generation** capturing the model name, latency, and token usage. FastAPI and Celery share a run ID so webhook ingestion returns immediately while the worker records the full pipeline; automatic webhook redeliveries reuse that run ID, whereas intentional re-reviews receive a fresh ID.

- **Privacy & Data Scope**: Local PR traces export IDs, counts, line coordinates, status, and usage while keeping prompts, model responses, and source code inside the review pipeline. Hosted experiments retain readable inputs and outputs for the six approved synthetic fixtures.
- **Context Sources**: PR reviews read team memory from PostgreSQL; Pinecone spans appear whenever a vector lookup runs inside an active trace (see [`server/README.md`](server/README.md)).

### Evaluation Metrics

| Metric | What It Checks |
|---|---|
| `agent_output_valid` | Returned agent response matches the expected schema and supported values. |
| `triage_route_valid` | Triage recommends agent names recognized by the worker. |
| `finding_anchors_valid` | Proposed inline locations map to valid lines in the PR diff with sufficient patch evidence. |
| `review_completed` | Review reached GitHub and Triagen persisted its successful outcome. |
| `expected_finding_anchor_recall` | A finding starts on an approved file and line range from the labeled fixture (checks placement; a reviewer still validates reasoning). |
| `clean_pr_has_no_findings` | A fixture labeled clean produces an empty findings list. |

> **Finding Anchors**: Each inline GitHub comment targets new-file line numbers from the PR patch; every line in a proposed range must appear on the right side of that patch. Findings without a verified anchor fall back to the review summary.

### Six-Fixture Experiments

Experiments ran against dataset snapshot `2026-12-16T01:37:33.385510+00:00` using `gpt-4o-mini` for triage and specialists and `gpt-4o` for aggregation across 4 labeled-location fixtures and 2 clean fixtures ([Hosted dataset](https://cloud.langfuse.com/project/cmxpdloi000q7ad0jldms8ihz/datasets/cmxpdma7209xjad0k1182yocn/items) · [`server/evals/pr_review_v1.json`](server/evals/pr_review_v1.json)):

| Run | Expected Locations Matched | Clean Fixtures with Zero Findings | Findings with Valid Inline Locations |
|---|---:|---:|---:|
| [Original baseline](https://cloud.langfuse.com/project/cmxpdloi000q7ad0jldms8ihz/experiments/results?baseline=657c5bac66a33013) | 1 of 4 | 1 of 2 | 6 of 6 |
| [Verified line selection](https://cloud.langfuse.com/project/cmxpdloi000q7ad0jldms8ihz/experiments/results?baseline=3ef9af2671e05914) | 2 of 4 | 2 of 2 | 5 of 5 |
| [Finding prompts revised](https://cloud.langfuse.com/project/cmxpdloi000q7ad0jldms8ihz/experiments/results?baseline=53ef82e98bd0143d) | 2 of 4 | 2 of 2 | 6 of 6 |
| [Replacement ranges narrowed](https://cloud.langfuse.com/project/cmxpdloi000q7ad0jldms8ihz/experiments/results?baseline=98a2b98e91dd2c11) | 4 of 4 | 1 of 2 | 6 of 6 |
| [Documentation filter added](https://cloud.langfuse.com/project/cmxpdloi000q7ad0jldms8ihz/experiments/results?baseline=942809df8f449c2a) | 4 of 4 | 2 of 2 | 4 of 4 |

Key improvements driven by these runs:
- **Style Anchoring** — Trims replacement lines that exactly match surrounding patch text so findings target the changed line (e.g., line 2 instead of an unchanged declaration on line 1) while preserving indentation.
- **Boundary Checks Before Cosmetics** — Updated the Style prompt to inspect boundary logic (such as `configured_size or 10` overriding an explicit zero) before suggesting naming tweaks, narrowing the anchor to line 2.
- **Clean Docstring Filtering** — Updated Style and Aggregator prompts to require a concrete documentation error or misleading omission, eliminating false-positive docstring expansions on clean PRs.

### Live Verification on AgroVision PR #5

Using signed local webhook deliveries, the FastAPI API and Celery worker executed the full pipeline and posted reviews directly to the PR commit. The initial live trace recorded **19 observations**, **6 model calls**, and **14,077 tokens** ([Initial live trace](https://cloud.langfuse.com/project/cmxpdloi000q7ad0jldms8ihz/traces/1476e0f9e9bd8badf7ca2a15e03fc848)).

| Review | Valid Inline Locations | Observation |
|---|---:|---|
| [Initial review](https://github.com/IT24102821/AgroVision/pull/5#pullrequestreview-6364941758) | 4 of 7 | Two findings pointed to `backend/app/main.py:65` and one to `backend/tests/test_api.py:81`, falling between diff hunks. |
| [Line-selection rerun](https://github.com/IT24102821/AgroVision/pull/5#pullrequestreview-6365065121) | 4 of 4 | Langfuse confirmed zero invalid or unverifiable locations; GitHub displayed all four inline comments. |
| [Latest prompt rerun](https://github.com/IT24102821/AgroVision/pull/5#pullrequestreview-6365377985) | 4 of 4 | Review completed and anchor checks passed; manual audit found one supported upload-timeout coverage gap while flagging three low-value comments. |

The latest run accurately caught the missing upload-timeout test (HTTP 408 handler without test coverage), while the remaining three comments either repeated behaviors already covered in the PR (HTTP 415 for missing `Content-Type`, `x-request-id` health check assertion) or suggested moving a nested helper without a concrete issue—highlighting why manual audits alongside Langfuse traces remain essential ([Latest trace](https://cloud.langfuse.com/project/cmxpdloi000q7ad0jldms8ihz/traces/a7af22e6499f6b592ffe814ba6239570) · [Reviewed PR diff](https://github.com/IT24102821/AgroVision/pull/5/files)).

---

## Development Roadmap

1. **Phase 1 — Foundation**: Next.js + FastAPI + Docker Compose scaffolding, Alembic schema, Clerk auth sync, GitHub App installation, and CI pipeline.
2. **Phase 2 — Core Review Pipeline**: GitHub webhook receiver, Celery workers, Triage/Security/Style/Aggregator agents, inline PR comments, and SSE progress.
3. **Phase 3 — Full Multi-Agent Review**: Test Coverage Agent, parallel Celery `group()` execution, per-repo agent configuration, re-reviews, rate limiting, and circuit breaker.
4. **Phase 4 — Intelligence (RAG & Memory)**: Pinecone on-demand indexing, Codebase Context Agent, and developer/repo/org memory management.
5. **Phase 5 — Dashboard, Analytics & Production**: Analytics & usage insights, Terraform GCP deployment (staging & production), Playwright E2E tests, and monitoring/alerting.

---

## License

This project is licensed under the **MIT License** — see the [LICENSE](LICENSE) file for details.
