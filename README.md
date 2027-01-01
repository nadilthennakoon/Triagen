# Triagen

**Autonomous Multi-Agent AI Code Review & Pull Request Triage Platform**

Triagen automates first-pass GitHub Pull Request reviews using an asynchronous multi-agent AI pipeline powered by **OpenAI** (`gpt-4o-mini` and `gpt-4o`). Built as a multi-tenant SaaS platform with **FastAPI**, **Next.js**, **Celery**, **PostgreSQL**, **Redis**, and **Pinecone**, it combines parallel specialist code analysis, on-demand codebase RAG, persistent team memory, and real-time Server-Sent Events (SSE) to deliver actionable inline review comments directly on GitHub.

---

## Why Triagen

Manual first-pass code reviews slow down engineering velocity and pull senior engineers into repetitive checks for missing tests, security oversights, and style drift. Triagen offloads initial triage and inspection to specialized AI agents that understand repository conventions—flagging concrete issues early so human reviewers can focus on architecture and business logic.

### Engineering Highlights

- **Asynchronous Multi-Agent Pipeline**: Decouples GitHub webhook ingestion (`202 Accepted` response) from Celery worker execution, running **Security**, **Style**, and **Test Coverage** agents concurrently before synthesizing results with an **Aggregator** agent.
- **On-Demand Codebase RAG**: Indexes changed files alongside import targets, sibling modules, and related tests into **Pinecone Serverless** (`text-embedding-3-small`) under isolated `{org_id}/{repo_id}` namespaces—avoiding stale full-repo vector syncs.
- **Multi-Tier Team Memory**: Combines short-lived Redis session state with persistent PostgreSQL memory across **Organization**, **Repository**, and **Developer** scopes so reviews enforce actual team conventions.
- **Evaluated with DeepEval**: Measured across a 40-PR synthetic benchmark and 22 standalone tests, improving required specialist routing from **32.5% to 100%** and final-review recall from **41.9% to 90.3%**.
- **Production-Ready Multi-Tenancy & Resilience**: Enforces strict `organization_id` isolation, Clerk RBAC, webhook signature verification (`HMAC-SHA256` / Svix) with delivery deduplication, Redis token-bucket rate limiting, GitHub API circuit breaking, and Terraform-managed GCP deployment.

---

## How It Works

When a developer opens or updates a Pull Request on GitHub, Triagen executes an end-to-end automated review pipeline without blocking GitHub webhooks:

1. **Webhook Ingestion** — GitHub sends a `pull_request` event to the FastAPI backend, which verifies the `HMAC-SHA256` signature, records the audit event in PostgreSQL, enqueues a Celery job, and responds with `202 Accepted`.
2. **Triage & Deterministic Routing** — A Celery worker fetches the PR diff and repository settings. The **Triage Agent** classifies PR scope and recommends specialists, while the orchestrator enforces required domain rules across the full changed-file list.
3. **Parallel Specialist Review** — Enabled specialists (**Security**, **Style**, **Test Coverage**) inspect the patch concurrently.
4. **Context Enrichment (RAG & Memory)** — The **Codebase Context Agent** embeds changed and related files into Pinecone on demand and applies organization, repository, and developer memories.
5. **Synthesis & Inline GitHub Review** — The **Aggregator Agent** validates specialist findings against PR intent and patch excerpts, deduplicates overlaps, prioritizes by severity, and posts a structured summary with inline line-level comments to GitHub.
6. **Real-Time Progress Streaming** — Execution milestones flow through Redis Pub/Sub and SSE to update the Next.js dashboard live.

<p align="center">
  <img src="assets/images/high-level-workflow-diagram.png" alt="Triagen High-Level Workflow" width="420" />
</p>

---

## System Architecture

<p align="center">
  <img src="assets/images/arctecture-overview-diagram.png" alt="Triagen Architecture Overview" width="760" />
</p>

Triagen is organized as a monorepo designed for **Google Cloud Run** in production and **Docker Compose** locally:

- **Frontend (`client/`)**: Next.js 16 (App Router, React 19, TypeScript), Clerk authentication, Tailwind CSS v4, shadcn/ui, TanStack Query, and Zustand.
- **Backend API (`server/`)**: Domain-driven FastAPI service exposing versioned `/api/v1/` REST routes, SSE review streams, Clerk JWT verification, and GitHub/Clerk webhook handlers.
- **Background Workers (`server/`)**: Celery 5 workers backed by Redis queues (`default`, `reviews`, `sync`) running the multi-agent pipeline with automatic retries and failure handling.
- **Data & Vector Layer**:
  - **PostgreSQL 16** (async SQLAlchemy 2.0 + Alembic) for multi-tenant organizations, repositories, PR reviews, findings, agent telemetry, and persistent team memory.
  - **Redis 7** for Celery brokering, Pub/Sub event streaming, temporary review state, and per-organization rate limiting.
  - **Pinecone Serverless** for scoped, on-demand repository embeddings (`text-embedding-3-small`).
- **Infrastructure (`infrastructure/`)**: Terraform modules and environment configurations for GCP Cloud Run, Cloud SQL, Memorystore, Secret Manager, Artifact Registry, VPC Connector, and IAM.

---

## Multi-Agent Review Pipeline

Triage inspects a diff sample and full changed-file summary to recommend specialists, while the orchestrator guarantees required coverage (for example, backend authorization changes always trigger Security, Style, and Test Coverage even if Triage selects fewer).

| Agent | Model | Responsibility |
|---|---|---|
| **Triage Agent** | `gpt-4o-mini` | Classifies PR size and risk and recommends specialist agents from changed files and PR intent. |
| **Security Agent** | `gpt-4o-mini` | Identifies OWASP Top 10 risks, injection vectors, exposed secrets, auth gaps, and risky dependency updates. |
| **Style Agent** | `gpt-4o-mini` | Evaluates changed behavior, clarity, and maintainability against stated PR goals with concrete impact. |
| **Test Coverage Agent** | `gpt-4o-mini` | Compares changed behavior against test updates to surface missing assertions and untested edge cases. |
| **Codebase Context Agent** | `gpt-4o-mini` | Embeds relevant files into Pinecone on demand and enforces repository, organization, and developer conventions. |
| **Aggregator Agent** | `gpt-4o` | Verifies findings against PR intent and patch hunks, removes duplicates, and formats the final review. |

> **Extensible Architecture**: Agents implement a shared base interface with Markdown prompts under `server/src/server/domains/agents/prompts/` and centralized registration, making it straightforward to introduce additional specialists.

---

## Codebase Context (RAG) & Memory

### On-Demand Per-PR RAG

Rather than maintaining costly continuous embeddings for entire repositories, Triagen indexes context only when a PR is reviewed:

- Collects changed files alongside import targets, directory siblings, related test files, and package configs.
- Chunks code by function/class, generates embeddings with `text-embedding-3-small`, and upserts to Pinecone under isolated `{org_id}/{repo_id}` namespaces.
- Retrieves top-K semantic matches during review and supports scoped cleanup afterward.

### Multi-Tier Memory

| Tier | Storage | Purpose | Example |
|---|---|---|---|
| **Temporary** | Redis (TTL) | Intermediate state shared within an active review session | Triage classification & partial findings |
| **Developer** | PostgreSQL (`developer_memories`) | Individual coding preferences and recurring feedback | *"Prefers functional style"* |
| **Repository** | PostgreSQL (`repo_memories`) | Repo-specific architecture, conventions, and known tech debt | *"Hexagonal layout; auth lives in `/src/auth/`"* |
| **Organization** | PostgreSQL (`org_memories`) | Organization-wide engineering standards and compliance rules | *"All public endpoints require OpenAPI schemas"* |

---

## Evaluation Benchmarks (DeepEval)

Triagen's review pipeline is benchmarked with a dedicated [DeepEval suite](server/tests/evals/README.md) using the [reviewed dataset](server/tests/evals/.dataset.json) covering **40 full synthetic PR reviews** and **22 standalone agent tests** (`gpt-4o-mini` for Triage/specialists, `gpt-4o` for Aggregator, and `gpt-5.4-mini-2026-03-17` as judge).

| Metric | Baseline | Current Candidate | Delta |
|---|---:|---:|---:|
| Required routes recommended by Triage | 39/120 (32.5%) | 120/120 (100%) | +67.5 pp |
| Required routes dispatched | 58/120 (48.3%) | 120/120 (100%) | +51.7 pp |
| Extra unnecessary specialist calls | 0 | 0 | 0 |
| Final-review recall | 26/62 (41.9%) | 56/62 (90.3%) | +48.4 pp |
| Unsupported findings share | 33/63 (52.4%) | 30/104 (28.8%) | −23.5 pp |
| Clean PRs flagged | 6/6 | 5/6 | −1 PR |
| Mean actionability (non-empty reviews) | 0.52 (40 PRs) | 0.52 (39 PRs) | 0.00 |
| Expected issues retained by standalone Aggregator | 24/24 | 24/24 | 0 |

- **Routing & Recall Gains**: On multi-concern PRs such as `owner-a`, the baseline dispatched only Style and missed both an authorization check and missing tests; the updated pipeline dispatched Security, Style, and Test Coverage and caught both.
- **Methodology & Transparency**: Baseline recorded commit `d04e453` and candidate 3 recorded `66416d8`. After invalid judge verdicts, baseline recovered six scores via exact reference matching and two by manual review, while candidate 3 recovered three scores via manual review of saved outputs. A separate [24-PR holdout set](server/tests/evals/holdout.json) is reserved for future validation, and reducing unsupported comments below 20% and clean-PR false positives remain active optimization targets.

---

## Tech Stack

| Layer | Technologies |
|---|---|
| **Frontend** | Next.js 16 (App Router, RSC), React 19, TypeScript, Tailwind CSS v4, shadcn/ui, TanStack Query, Zustand, Clerk |
| **Backend** | Python 3.13+, FastAPI, Pydantic Settings, SQLAlchemy 2.0 (async), Alembic, `uv`, `structlog` |
| **AI & Retrieval** | OpenAI (`gpt-4o-mini`, `gpt-4o`, `text-embedding-3-small`), Pinecone Serverless |
| **Async & Caching** | Celery 5, Redis 7 |
| **Database** | PostgreSQL 16 (`asyncpg`) |
| **Testing & Quality** | `pytest`, DeepEval, `ruff`, `mypy`, ESLint, Playwright |
| **Infrastructure & CI/CD** | Docker, Docker Compose, Terraform, Google Cloud Platform (Cloud Run, Cloud SQL, Memorystore, Secret Manager), GitHub Actions |

---

## Repository Structure

```text
Triagen/
├── client/                     # Next.js 16 frontend (App Router, dashboard, Playwright E2E)
├── server/                     # FastAPI backend, Celery workers, AI agents, Alembic migrations
│   ├── src/server/
│   │   ├── domains/            # agents, analytics, auth, github, memory, repositories, reviews, webhooks
│   │   ├── infrastructure/     # database, redis, pinecone, celery_app, sse, rate_limiter, circuit_breaker
│   │   └── workers/            # Celery task definitions (review, sync, indexing)
│   ├── migrations/             # Alembic database migrations
│   └── tests/                  # Unit, integration, and DeepEval evaluation suites
├── infrastructure/
│   └── terraform/              # GCP modules & staging/production environments
├── assets/
│   ├── docs/implementation_plan.md
│   └── images/                 # Architecture & workflow diagrams
├── .github/workflows/          # CI and deployment workflows
├── docker-compose.yml          # Local stack (PostgreSQL, Redis, API, Celery Worker, Client)
├── Makefile                    # Unified dev, lint, test, migration, and Terraform commands
└── LICENSE                     # MIT License
```

---

## Getting Started

### Prerequisites

- **Python 3.13+** and [`uv`](https://docs.astral.sh/uv/)
- **Node.js 20+** and `npm`
- **Docker & Docker Compose** (provisions PostgreSQL 16 and Redis 7 automatically)
- Credentials for **Clerk**, a **GitHub App**, **OpenAI**, and **Pinecone**

### 1. Clone & Install Dependencies

```bash
git clone <your-repo-url>
cd Triagen
make install
```

### 2. Configure Environment Variables

Copy the backend environment template and populate your API keys:

```bash
cp server/.env.example server/.env
```

Create `client/.env.local` for the frontend:

```bash
NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY=pk_test_...
NEXT_PUBLIC_CLERK_SIGN_IN_URL=/sign-in
NEXT_PUBLIC_CLERK_SIGN_UP_URL=/sign-up
NEXT_PUBLIC_API_URL=http://localhost:8000
CLERK_SECRET_KEY=sk_test_...
```

> See [`server/.env.example`](server/.env.example) and [Section 13 of the Implementation Plan](assets/docs/implementation_plan.md#13-configuration-environment-variables) for full environment documentation.

### 3. Run Migrations & Start the Stack

```bash
make db-migrate
make dev
```

Or run services individually across terminals (`make dev-server`, `make dev-worker`, `make dev-client`), and optionally seed sample reviews with `make seed-demo`.

### Common Commands

| Command | Description |
|---|---|
| `make lint` | Run `ruff` (backend) and ESLint + `tsc --noEmit` (frontend) |
| `make format` | Auto-fix and format Python code with `ruff` |
| `make test` | Run backend `pytest` suite |
| `make test-coverage` | Run backend tests with coverage reporting |
| `make test-e2e` | Run Playwright end-to-end tests |
| `make tf-plan` / `make tf-apply` | Plan or apply GCP Terraform infrastructure |

---

## API Overview

All application routes are versioned under `/api/v1/`:

- **Users & Auth**: `/api/v1/users/me`, `/api/v1/users/me/organizations`
- **Webhooks**: `POST /api/v1/webhooks/github` (`HMAC-SHA256`), `POST /api/v1/webhooks/clerk` (Svix)
- **Organizations & Repositories**: `/api/v1/organizations/:org_id`, repository management, and per-repo agent `/config`
- **Pull Requests & Reviews**: `/pull-requests`, `/reviews/:review_id`, `/re-review`, and `/stream` (SSE)
- **Memory & Analytics**: Organization/repository/developer memory CRUD and `/analytics/overview`, `/reviews`, `/agents`, `/developers`
- **GitHub App & Health**: `/api/v1/github/install-url`, `/repositories/connect`, `GET /health`, `GET /ready`

---

## Roadmap

1. **Foundation** — Next.js + FastAPI + Docker Compose scaffolding, Alembic schema, Clerk auth sync, GitHub App integration, and CI pipeline.
2. **Core Review Pipeline** — GitHub webhook ingestion, Celery workers, Triage/Security/Style/Aggregator agents, inline PR comments, and SSE streaming.
3. **Parallel Multi-Agent Execution** — Test Coverage Agent, parallel Celery execution, per-repo agent configuration, re-reviews, rate limiting, and circuit breaking.
4. **Codebase Intelligence (RAG & Memory)** — On-demand Pinecone indexing, Codebase Context Agent, and developer/repo/org memory management.
5. **Analytics & Production Hardening** — Usage analytics, Terraform GCP staging/production environments, Playwright E2E coverage, and DeepEval quality tuning.

---

## License

This project is licensed under the **MIT License** — see [LICENSE](LICENSE) for details.
