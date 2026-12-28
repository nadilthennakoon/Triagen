"""Unit tests for webhook verification."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from contextvars import ContextVar
from unittest.mock import AsyncMock, patch
from uuid import NAMESPACE_URL, uuid4, uuid5

import pytest
from httpx import AsyncClient
from sqlalchemy.dialects.postgresql.dml import Insert

from server.config import get_settings
from server.domains.webhooks.models import WebhookEvent


def _sign_payload(secret: str, body: bytes) -> str:
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


@pytest.fixture
def github_delivery(mock_db_session: AsyncMock) -> tuple[bytes, dict[str, str], WebhookEvent]:
    payload = {
        "action": "opened",
        "number": 1,
        "pull_request": {
            "id": 100,
            "number": 1,
            "title": "Initial feature",
            "state": "open",
            "user": {"id": 1, "login": "testuser"},
            "head": {"ref": "feature", "sha": "1234567890abcdef"},
            "base": {"ref": "main", "sha": "abcdef1234567890"},
        },
        "repository": {
            "id": 200,
            "name": "repo",
            "full_name": "org/repo",
            "owner": {"id": 1, "login": "org"},
        },
        "installation": {"id": 300},
    }

    body_bytes = json.dumps(payload).encode("utf-8")
    secret = get_settings().github_webhook_secret

    headers = {
        "X-GitHub-Event": "pull_request",
        "X-GitHub-Delivery": "delivery-123",
        "Content-Type": "application/json",
    }
    if secret:
        headers["X-Hub-Signature-256"] = _sign_payload(secret, body_bytes)

    event = WebhookEvent(
        id=str(uuid4()),
        event_type="pull_request",
        action="opened",
        payload=payload,
        processing_status="pending",
    )
    inserted = False
    row_lock = asyncio.Lock()
    locked = ContextVar("webhook_row_locked", default=False)

    async def scalar(statement):
        nonlocal inserted
        if isinstance(statement, Insert):
            assert "ON CONFLICT (delivery_id) DO NOTHING" in str(statement.compile())
            if inserted:
                return None
            inserted = True
            return event.id
        assert "FOR UPDATE" in str(statement)
        await row_lock.acquire()
        locked.set(True)
        return event

    async def commit() -> None:
        if locked.get():
            row_lock.release()
            locked.set(False)

    mock_db_session.scalar.side_effect = scalar
    mock_db_session.commit.side_effect = commit
    return body_bytes, headers, event


async def test_concurrent_webhook_deliveries_enqueue_once(
    client: AsyncClient, github_delivery
) -> None:
    body, headers, event = github_delivery
    with patch("server.workers.review_tasks.process_github_pr_review.apply_async") as publish:
        first, second = await asyncio.gather(
            *(
                client.post("/api/v1/webhooks/github", content=body, headers=headers)
                for _ in range(2)
            )
        )

    for response in (first, second):
        assert response.status_code == 202
        assert response.json() == {"status": "accepted", "event_id": event.id}
    publish.assert_called_once()
    assert publish.call_args.kwargs["args"] == (event.id,)
    assert publish.call_args.kwargs["task_id"] == str(
        uuid5(NAMESPACE_URL, f"triagen:github-review:{event.id}")
    )
    assert publish.call_args.kwargs["headers"]["review_trigger"] == "webhook"
    assert isinstance(publish.call_args.kwargs["headers"]["review_enqueued_at"], float)
    assert event.processing_status == "queued"


async def test_failed_publication_can_be_redelivered(client: AsyncClient, github_delivery) -> None:
    body, headers, event = github_delivery
    with patch("server.workers.review_tasks.process_github_pr_review.apply_async") as publish:
        publish.side_effect = [ConnectionError("broker unavailable"), None]
        first = await client.post("/api/v1/webhooks/github", content=body, headers=headers)
        assert event.processing_status == "pending"
        second = await client.post("/api/v1/webhooks/github", content=body, headers=headers)
    assert first.status_code == second.status_code == 202
    assert publish.call_count == 2
    assert publish.call_args_list[0].kwargs["task_id"] == publish.call_args.kwargs["task_id"]
    assert event.processing_status == "queued"
