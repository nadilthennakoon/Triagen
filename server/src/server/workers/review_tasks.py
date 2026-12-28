"""PullSense Server — Workers: Background Celery tasks for PR review execution."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from time import perf_counter
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from sqlalchemy import select

from server.domains.agents.orchestrator import ReviewOrchestrator
from server.domains.github.client import GitHubClient
from server.domains.github.comments import post_github_review
from server.domains.memory.service import MemoryService
from server.domains.repositories.repository import RepositoryManagerRepository
from server.domains.reviews.models import Review
from server.domains.reviews.repository import (
    PullRequestRepository,
    RepositoryEntityRepository,
    ReviewRepository,
)
from server.domains.webhooks.models import WebhookEvent
from server.infrastructure import get_logger
from server.infrastructure.celery_app import celery_app
from server.infrastructure.database import create_engine, create_session_factory
from server.infrastructure.observability import (
    get_worker_client,
    observe,
    score,
    update,
    use_client,
)
from server.infrastructure.sse import publish_review_event

logger = get_logger(__name__)


def _run_async[T](coro: Coroutine[Any, Any, T]) -> T:
    """Helper to run async coroutines synchronously within a Celery task."""
    return asyncio.run(coro)


async def enqueue_pr_review(webhook_event_id: str, run_id: str, *, trigger: str) -> None:
    await asyncio.to_thread(
        process_github_pr_review.apply_async,
        args=(webhook_event_id,),
        task_id=run_id,
        headers={"review_trigger": trigger, "review_enqueued_at": datetime.now(UTC).timestamp()},
    )


@celery_app.task(
    bind=True,
    name="server.workers.review_tasks.process_github_pr_review",
    max_retries=3,
    default_retry_delay=30,
)
def process_github_pr_review(self: Any, webhook_event_id: str) -> dict[str, Any]:
    """Execute the end-to-end multi-agent review pipeline for an incoming GitHub PR webhook."""
    task_id = self.request.id or str(uuid4())
    try:
        run_id = str(UUID(task_id))
    except ValueError:
        run_id = str(uuid5(NAMESPACE_URL, f"triagen:review-task:{task_id}"))
    headers = self.request.headers or {}
    trigger = headers.get("review_trigger")
    if trigger not in ("webhook", "re-review"):
        trigger = "legacy"
    logger.info("review_task_started", webhook_event_id=webhook_event_id, review_id=run_id)
    return _run_async(
        _execute_pr_review(
            webhook_event_id, run_id, trigger=trigger, enqueued_at=headers.get("review_enqueued_at")
        )
    )


async def _execute_pr_review(
    webhook_event_id: str,
    run_id: str,
    *,
    trigger: str = "legacy",
    enqueued_at: float | None = None,
) -> dict[str, Any]:
    """Core async execution logic for PR review."""
    engine = create_engine()
    session_factory = create_session_factory(engine)

    async with AsyncExitStack() as stack:
        stack.push_async_callback(engine.dispose)
        session = await stack.enter_async_context(session_factory())
        # 1. Fetch raw webhook event
        stmt = select(WebhookEvent).where(WebhookEvent.id == webhook_event_id).with_for_update()
        result = await session.execute(stmt)
        webhook_event = result.scalar_one_or_none()

        if not webhook_event:
            logger.error("webhook_event_not_found", event_id=webhook_event_id)
            return {"status": "error", "message": "Webhook event not found"}

        if await session.scalar(select(Review.id).where(Review.id == run_id)):
            return {"status": "duplicate", "review_id": run_id}

        if trigger == "webhook" and webhook_event.processing_status not in {"queued", "pending"}:
            return {"status": "skipped", "message": "Webhook delivery already handled"}
        update_webhook = trigger != "re-review"

        payload = webhook_event.payload
        repo_data = payload.get("repository", {})
        pr_data = payload.get("pull_request", {})
        installation_data = payload.get("installation", {})

        repo_github_id = repo_data.get("id")
        repo_full_name = repo_data.get("full_name", "")
        pr_number = pr_data.get("number")
        github_pr_id = pr_data.get("id")
        installation_id = installation_data.get("id")

        # Verify PR state and distinct branches
        head_branch = pr_data.get("head", {}).get("ref", "")
        base_branch = pr_data.get("base", {}).get("ref", "main")
        pr_state = pr_data.get("state", "open")

        if pr_state != "open" or head_branch == base_branch:
            logger.info(
                "skipping_invalid_pr_review",
                repo=repo_full_name,
                pr_number=pr_number,
                state=pr_state,
                head=head_branch,
                base=base_branch,
            )
            if update_webhook:
                webhook_event.processing_status = "skipped"
            await session.commit()
            return {"status": "skipped", "message": "PR is closed or matches base branch"}

        repo_repo = RepositoryEntityRepository(session)
        pr_repo = PullRequestRepository(session)
        review_repo = ReviewRepository(session)

        # 2. Check Repository connection
        repo_entity = await repo_repo.get_by_github_id(repo_github_id)
        if repo_entity is None or not repo_entity.is_active:
            logger.info("skipping_unconnected_repository_review", repo=repo_full_name)
            if update_webhook:
                webhook_event.processing_status = "skipped"
            await session.commit()
            return {
                "status": "skipped",
                "message": f"Repository {repo_full_name} is not connected in Triagen",
            }

        # Check per-repository auto-review toggle
        repo_mgr = RepositoryManagerRepository(session)
        repo_config = await repo_mgr.get_or_create_config(repo_entity.id)
        if not repo_config.auto_review_enabled:
            logger.info("auto_review_disabled_for_repo", repo=repo_full_name)
            if update_webhook:
                webhook_event.processing_status = "skipped"
            await session.commit()
            return {"status": "skipped", "message": "Auto review disabled for repository"}

        pr_entity = await pr_repo.create_or_update(
            repository_id=repo_entity.id,
            github_pr_id=github_pr_id,
            pr_number=pr_number,
            title=pr_data.get("title", ""),
            author_github_username=pr_data.get("user", {}).get("login"),
            head_sha=pr_data.get("head", {}).get("sha", ""),
            base_branch=pr_data.get("base", {}).get("ref", "main"),
            head_branch=pr_data.get("head", {}).get("ref", ""),
            status=pr_data.get("state", "open"),
            additions=pr_data.get("additions", 0),
            deletions=pr_data.get("deletions", 0),
            changed_files=pr_data.get("changed_files", 0),
        )

        # 3. Create Review in pending status
        review = await review_repo.create_review(
            pull_request_id=pr_entity.id,
            webhook_event_id=webhook_event.id,
            status="triaging",
            review_id=run_id,
        )
        review.started_at = datetime.now(UTC)
        if update_webhook:
            webhook_event.processing_status = "processing"
        await session.commit()

        # Progress callback for SSE broadcasting
        async def on_progress(event_type: str, data: dict[str, Any]) -> None:
            await publish_review_event(run_id, event_type, data)

        started = perf_counter()
        failed_specialists: int | None = None
        queue_age_ms = None
        if isinstance(enqueued_at, (int, float)) and 0 < enqueued_at < 1e12:
            queue_age_ms = max(0, int((review.started_at.timestamp() - enqueued_at) * 1000))

        with (
            use_client(get_worker_client()),
            observe(
                "pr-review",
                review_id=run_id,
                input={
                    "review_id": run_id,
                    "organization_id": repo_entity.organization_id,
                    "repository_id": repo_entity.id,
                    "pr_number": pr_number,
                    "trigger": trigger,
                    "queue_age_ms": queue_age_ms,
                    "worker_started_at": review.started_at.isoformat(),
                },
            ) as root,
        ):
            try:
                await on_progress("review.fetching_pr", {"stage": "fetching_diff"})
                with observe("github-pr-context", "tool"):
                    gh_client = GitHubClient(installation_id)
                    owner, repo_short = repo_full_name.split("/", 1)
                    pr_context = await gh_client.get_full_pr_context(owner, repo_short, pr_number)

                with observe(
                    "team-memory", "retriever", input={"scope": ["organization", "repository"]}
                ) as retrieval:
                    memory_bundle = await MemoryService(session).get_review_memory_bundle(
                        organization_id=repo_entity.organization_id,
                        repository_id=repo_entity.id,
                    )
                    update(
                        retrieval,
                        output={
                            "organization_count": len(memory_bundle.org_memories),
                            "repository_count": len(memory_bundle.repo_memories),
                            "developer_count": len(memory_bundle.developer_memories),
                        },
                    )

                orch_result = await ReviewOrchestrator().run_pipeline(
                    pr_context, memory_bundle=memory_bundle, on_progress=on_progress
                )
                failed_specialists = orch_result.failed_specialists

                with observe("persist-review-results"):
                    findings_dicts = [
                        f.model_dump() for f in orch_result.aggregator_output.findings
                    ]
                    saved_findings = await review_repo.save_findings(run_id, findings_dicts)
                    for tele in orch_result.agent_telemetries:
                        await review_repo.save_agent_run(
                            review_id=run_id,
                            agent_name=tele.agent_name,
                            model_used=tele.model_used,
                            status=tele.status,
                            duration_ms=tele.duration_ms,
                            input_tokens=tele.input_tokens,
                            output_tokens=tele.output_tokens,
                            raw_output=tele.raw_output,
                            error_message=tele.error_message,
                        )

                await on_progress("review.posting_to_github", {"stage": "posting_review"})
                github_review_id = await post_github_review(
                    installation_id=installation_id,
                    owner=owner,
                    repo=repo_short,
                    pr_number=pr_number,
                    commit_sha=pr_context.head_sha,
                    review=review,
                    findings=saved_findings,
                    files=pr_context.files,
                )

                with observe("commit-review-outcome"):
                    await review_repo.update_review(
                        review,
                        status="completed",
                        triage_classification=orch_result.triage.classification,
                        triage_metadata=orch_result.triage.model_dump(),
                        summary=orch_result.aggregator_output.summary,
                        total_findings=len(saved_findings),
                        critical_count=sum(f.severity == "critical" for f in saved_findings),
                        warning_count=sum(f.severity == "warning" for f in saved_findings),
                        suggestion_count=sum(f.severity == "suggestion" for f in saved_findings),
                        github_review_id=github_review_id,
                        duration_ms=orch_result.total_duration_ms,
                        total_tokens_used=orch_result.total_tokens,
                        completed_at=datetime.now(UTC),
                    )
                    if update_webhook:
                        webhook_event.processing_status = "completed"
                        webhook_event.error_message = None
                    await session.commit()
            except Exception as error:
                error_type = type(error).__name__
                logger.error("review_pipeline_failed", review_id=run_id, error_type=error_type)
                update(
                    root,
                    output={
                        "status": "failed",
                        "duration_ms": int((perf_counter() - started) * 1000),
                        "failed_specialists": failed_specialists,
                    },
                )
                score(root, "review_completed", False, trace_level=True)
                try:
                    await session.rollback()
                    await session.refresh(review)
                    await review_repo.update_review(
                        review,
                        status="failed",
                        error_message=error_type,
                        completed_at=datetime.now(UTC),
                    )
                    if update_webhook:
                        webhook_event.processing_status = "failed"
                        webhook_event.error_message = error_type
                    await session.commit()
                except Exception as persistence_error:
                    logger.error(
                        "review_failure_record_failed",
                        review_id=run_id,
                        error_type=type(persistence_error).__name__,
                    )
                await on_progress("review.failed", {"stage": "failed", "error": error_type})
                raise

            update(
                root,
                output={
                    "status": "completed",
                    "duration_ms": int((perf_counter() - started) * 1000),
                    "failed_specialists": failed_specialists,
                    "findings_count": len(saved_findings),
                },
            )
            if failed_specialists:
                update(root, level="WARNING", status_message="partial_specialist_results")
            score(root, "review_completed", True, trace_level=True)

        await on_progress(
            "review.completed",
            {
                "stage": "completed",
                "github_review_id": github_review_id,
                "findings_count": len(saved_findings),
            },
        )
        logger.info(
            "review_pipeline_succeeded",
            review_id=run_id,
            pr_number=pr_number,
            total_findings=len(saved_findings),
            duration_ms=orch_result.total_duration_ms,
        )
        return {
            "status": "success",
            "review_id": run_id,
            "findings_count": len(saved_findings),
            "github_review_id": github_review_id,
        }
