"""Tests for publishing review progress over Redis."""

import json
from unittest.mock import AsyncMock

import pytest
from structlog.testing import capture_logs

from server.infrastructure import sse


async def test_publish_review_event_logs_success(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = AsyncMock()
    monkeypatch.setattr(sse, "get_redis", lambda: redis)

    with capture_logs() as logs:
        await sse.publish_review_event("review-id", "review.failed", {"stage": "failed"})

    redis.publish.assert_awaited_once()
    channel, raw_message = redis.publish.call_args.args
    assert channel == "review:review-id"
    assert json.loads(raw_message) == {
        "review_id": "review-id",
        "event": "review.failed",
        "data": {"stage": "failed"},
    }
    assert logs == [
        {
            "event": "sse_event_published",
            "channel": "review:review-id",
            "event_type": "review.failed",
            "log_level": "debug",
        }
    ]
