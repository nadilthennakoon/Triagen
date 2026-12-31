from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import AsyncClient

from server.domains.agents.base import AggregatorOutput, TriageOutput
from server.domains.agents.orchestrator import ReviewOrchestrationResult
from server.domains.auth.middleware import get_auth_context
from server.domains.memory.schemas import MemoryContextBundle
from server.domains.reviews.models import Review
from server.domains.webhooks.models import WebhookEvent
from server.workers import review_tasks


def test_legacy_and_new_celery_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    execute = AsyncMock(return_value={"status": "success"})
    monkeypatch.setattr(review_tasks, "_execute_pr_review", execute)
    task = review_tasks.process_github_pr_review
    event_id, task_id = str(uuid4()), str(uuid4())
    for headers, trigger, timestamp in (
        (None, "legacy", None),
        ({"review_trigger": "webhook", "review_enqueued_at": 123.0}, "webhook", 123.0),
    ):
        task.push_request(id=task_id, headers=headers)
        try:
            assert task.run(event_id) == {"status": "success"}
        finally:
            task.pop_request()
        execute.assert_awaited_with(event_id, task_id, trigger=trigger, enqueued_at=timestamp)


@pytest.fixture
def claimed_review(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    run_id = str(uuid4())
    event = WebhookEvent(
        id=str(uuid4()),
        processing_status="queued",
        payload={
            "repository": {"id": 17, "full_name": "private/repo"},
            "installation": {"id": 2},
            "pull_request": {"number": 3, "id": 4, "head": {"ref": "feature", "sha": "abc"}},
        },
    )
    session = AsyncMock()
    query = Mock()
    query.scalar_one_or_none.return_value = event
    session.execute.return_value = query
    session.scalar.return_value = None
    session_manager = MagicMock()
    session_manager.__aenter__.return_value = session
    engine = SimpleNamespace(dispose=AsyncMock())
    monkeypatch.setattr(review_tasks, "create_engine", lambda: engine)
    monkeypatch.setattr(
        review_tasks, "create_session_factory", lambda _engine: lambda: session_manager
    )

    review = Review(id=run_id, status="triaging")
    review_repo = SimpleNamespace(
        create_review=AsyncMock(return_value=review),
        update_review=AsyncMock(),
        save_findings=AsyncMock(return_value=[]),
        save_agent_run=AsyncMock(),
    )
    repo = SimpleNamespace(id=str(uuid4()), organization_id=str(uuid4()), is_active=True)
    pr = SimpleNamespace(id=str(uuid4()), head_sha="abc")
    monkeypatch.setattr(review_tasks, "ReviewRepository", lambda _session: review_repo)
    monkeypatch.setattr(
        review_tasks,
        "RepositoryEntityRepository",
        lambda _session: SimpleNamespace(get_by_github_id=AsyncMock(return_value=repo)),
    )
    monkeypatch.setattr(
        review_tasks,
        "PullRequestRepository",
        lambda _session: SimpleNamespace(create_or_update=AsyncMock(return_value=pr)),
    )
    monkeypatch.setattr(
        review_tasks,
        "RepositoryManagerRepository",
        lambda _session: SimpleNamespace(
            get_or_create_config=AsyncMock(return_value=SimpleNamespace(auto_review_enabled=True))
        ),
    )
    fetch = AsyncMock(return_value=SimpleNamespace(head_sha="current-head", files=[]))
    monkeypatch.setattr(
        review_tasks,
        "GitHubClient",
        lambda _installation: SimpleNamespace(get_full_pr_context=fetch),
    )
    monkeypatch.setattr(
        review_tasks,
        "MemoryService",
        lambda _session: SimpleNamespace(
            get_review_memory_bundle=AsyncMock(return_value=MemoryContextBundle())
        ),
    )
    pipeline = AsyncMock(
        return_value=ReviewOrchestrationResult(
            TriageOutput(), AggregatorOutput(), [], 0, 1, failed_specialists=1
        )
    )
    monkeypatch.setattr(
        review_tasks, "ReviewOrchestrator", lambda: SimpleNamespace(run_pipeline=pipeline)
    )
    post = AsyncMock(return_value=123)
    progress = AsyncMock()
    monkeypatch.setattr(review_tasks, "post_github_review", post)
    monkeypatch.setattr(review_tasks, "publish_review_event", progress)
    client = MagicMock()
    client.create_trace_id.return_value = "a" * 32
    monkeypatch.setattr(review_tasks, "get_worker_client", lambda: client)
    return SimpleNamespace(
        run_id=run_id,
        event=event,
        engine=engine,
        session=session,
        review_repo=review_repo,
        pipeline=pipeline,
        post=post,
        client=client,
        progress=progress,
        fetch=fetch,
    )


async def test_claimed_review_is_traced_once(claimed_review: SimpleNamespace) -> None:
    review = claimed_review
    result = await review_tasks._execute_pr_review(
        review.event.id, review.run_id, trigger="webhook"
    )
    assert result["status"] == "success"
    assert review.event.processing_status == "completed"
    review.post.assert_awaited_once()
    assert review.post.call_args.kwargs["commit_sha"] == review.fetch.return_value.head_sha
    assert review.post.call_args.kwargs["files"] is review.fetch.return_value.files
    review.review_repo.create_review.assert_awaited_once()
    assert review.review_repo.create_review.call_args.kwargs["review_id"] == review.run_id
    review.client.create_trace_id.assert_called_once_with(seed=review.run_id)
    root = review.client.start_as_current_observation.call_args_list[0].kwargs
    assert root["trace_context"] == {"trace_id": "a" * 32}
    assert root["input"]["review_id"] == review.run_id
    review.client.create_score.assert_not_called()
    observation = review.client.start_as_current_observation.return_value.__enter__.return_value
    assert any(
        call.kwargs.get("output", {}).get("status") == "completed"
        for call in observation.update.call_args_list
    )
    assert review.progress.call_args_list[-1].args[1] == "review.completed"

    review.session.scalar.return_value = review.run_id
    replay = await review_tasks._execute_pr_review(
        review.event.id, review.run_id, trigger="webhook"
    )
    assert replay["status"] == "duplicate"
    review.post.assert_awaited_once()
    review.client.create_trace_id.assert_called_once()
    assert review.engine.dispose.await_count == 2


async def test_posting_failure_records_trace_status(claimed_review: SimpleNamespace) -> None:
    review = claimed_review
    review.post.side_effect = ConnectionError("synthetic secret in provider message")
    with pytest.raises(ConnectionError):
        await review_tasks._execute_pr_review(review.event.id, review.run_id, trigger="webhook")
    assert review.event.processing_status == "failed"
    review.session.rollback.assert_awaited_once()
    review.client.create_score.assert_not_called()
    observation = review.client.start_as_current_observation.return_value.__enter__.return_value
    assert any(
        call.kwargs.get("output", {}).get("status") == "failed"
        for call in observation.update.call_args_list
    )
    assert review.review_repo.update_review.call_args.kwargs["error_message"] == "ConnectionError"
    assert review.progress.call_args_list[-1].args[1] == "review.failed"


async def test_intentional_rereviews_enqueue_distinct_runs(
    app: FastAPI,
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app.dependency_overrides[get_auth_context] = lambda: None
    review = Review(id=str(uuid4()), webhook_event_id=str(uuid4()))
    monkeypatch.setattr(
        "server.domains.reviews.repository.ReviewRepository.get_review_by_id",
        AsyncMock(return_value=review),
    )
    publish = AsyncMock()
    monkeypatch.setattr(review_tasks, "enqueue_pr_review", publish)
    for _ in range(2):
        assert (await client.post(f"/api/v1/reviews/{review.id}/re-review")).status_code == 202
    first, second = publish.await_args_list
    assert first.args[0] == second.args[0] == review.webhook_event_id
    assert first.args[1] != second.args[1]
    assert first.kwargs == second.kwargs == {"trigger": "re-review"}
