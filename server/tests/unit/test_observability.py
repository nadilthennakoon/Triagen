from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from langfuse import Langfuse
from openai.types.completion_usage import CompletionUsage, PromptTokensDetails
from opentelemetry.sdk.trace.export import SpanExportResult
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from server.config import Settings
from server.domains.agents.orchestrator import ReviewOrchestrator
from server.domains.github.comments import post_github_review
from server.domains.github.schemas import GitHubFileChange, PRDiffContext
from server.domains.reviews.models import Review, ReviewFinding
from server.infrastructure import observability
from server.infrastructure.observability import observe, update, use_client
from server.infrastructure.pinecone import PineconeVectorStore

SENTINEL = "synthetic-private-source-and-token-sentinel"


@pytest.fixture
def tracing(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("LANGFUSE_TRACING_ENABLED", "true")
    exporter = InMemorySpanExporter()
    client = Langfuse(
        public_key=f"test-{uuid4()}",
        secret_key="test",
        base_url="https://langfuse.invalid",
        span_exporter=exporter,
    )
    scores = Mock()
    monkeypatch.setattr(client, "create_score", scores)
    yield client, exporter, scores
    client.shutdown()


def _context() -> PRDiffContext:
    return PRDiffContext(
        repo_full_name=SENTINEL,
        pr_number=7,
        title=SENTINEL,
        description=SENTINEL,
        author=SENTINEL,
        base_branch="main",
        head_branch="sample",
        head_sha="a" * 40,
        additions=1,
        deletions=0,
        changed_files_count=1,
        raw_diff=SENTINEL,
        files=[
            GitHubFileChange(filename=SENTINEL, additions=1, patch=f"@@ -0,0 +1 @@\n+{SENTINEL}")
        ],
    )


async def test_concurrent_reviews_export_nested_observations_without_content(
    tracing,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, exporter, scores = tracing
    active_specialists = 0
    overlapped = asyncio.Event()
    finding = {
        "severity": "warning",
        "file_path": SENTINEL,
        "start_line": 1,
        "title": SENTINEL,
        "description": SENTINEL,
        "code_snippet": SENTINEL,
    }

    async def completion(*, messages, **_kwargs):
        system = messages[0]["content"]
        assert SENTINEL in messages[1]["content"]
        if "Triage Agent" in system:
            content = {
                "classification": "medium",
                "summary": SENTINEL,
                "risk_score": 5,
                "recommended_agents": ["security", "style"],
            }
        elif "lead AI reviewer" in system:
            content = {"summary": SENTINEL, "findings": [finding]}
        else:
            nonlocal active_specialists
            active_specialists += 1
            if active_specialists == 4:
                overlapped.set()
            await overlapped.wait()
            if "Style" in system:
                raise RuntimeError(SENTINEL)
            content = {"findings": [finding]}
        return SimpleNamespace(
            model="gpt-4o-mini-2024-07-18",
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(content)))],
            usage=CompletionUsage(
                prompt_tokens=12,
                completion_tokens=4,
                total_tokens=16,
                prompt_tokens_details=PromptTokensDetails(cached_tokens=5),
            ),
        )

    create = AsyncMock(side_effect=completion)
    monkeypatch.setattr(
        "server.domains.agents.runner.get_openai_client",
        lambda *_: SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        ),
    )

    async def review(run_id: str):
        with use_client(client), observe("pr-review", review_id=run_id):
            return await ReviewOrchestrator().run_pipeline(_context())

    ids = (str(uuid4()), str(uuid4()))
    async with asyncio.timeout(5):
        results = await asyncio.gather(*(review(run_id) for run_id in ids))
    assert [result.failed_specialists for result in results] == [1, 1]
    assert create.await_count == 8
    client.flush()
    spans = exporter.get_finished_spans()
    assert SENTINEL not in str([(span.attributes, span.events, span.status) for span in spans])
    for run_id in ids:
        trace_id = int(client.create_trace_id(seed=run_id), 16)
        grouped = [span for span in spans if span.context.trace_id == trace_id]
        root = next(span for span in grouped if span.name == "pr-review")
        assert root.attributes["langfuse.internal.as_root"] is True
        chain = next(span for span in grouped if span.name == "review-pipeline")
        assert chain.parent.span_id == root.context.span_id
        agents = {span.context.span_id: span for span in grouped if span.parent == chain.context}
        assert {span.name for span in agents.values()} == {
            "triage",
            "security",
            "style",
            "aggregator",
        }
        generations = [span for span in grouped if span.name == "openai-chat-completion"]
        assert {span.parent.span_id for span in generations} == agents.keys()
        assert (
            sum(
                span.attributes.get("langfuse.observation.level") == "ERROR"
                for span in agents.values()
            )
            == 1
        )
        used = next(span for span in generations if agents[span.parent.span_id].name == "triage")
        assert used.attributes["langfuse.observation.model.name"] == "gpt-4o-mini-2024-07-18"
        assert "cached_tokens" in str(used.attributes)
        aggregator = next(span for span in agents.values() if span.name == "aggregator")
        output = json.loads(aggregator.attributes["langfuse.observation.output"])
        assert output["findings_count"] == 1
        assert output["anchor_counts"] == {"valid": 1, "invalid": 0, "unverifiable": 0}
    scores.assert_not_called()


def test_disabled_missing_configuration_and_failed_initialization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    constructor = Mock(side_effect=ConnectionError(SENTINEL))
    monkeypatch.setattr("langfuse.Langfuse", constructor)
    monkeypatch.setattr(observability, "_worker_client", None)
    monkeypatch.setattr(observability, "_initialized", False)
    settings = Settings(langfuse_tracing_enabled=False)
    monkeypatch.setattr(observability, "get_settings", lambda: settings)
    assert observability.get_worker_client() is None
    settings.langfuse_tracing_enabled = True
    observability._initialized = False
    assert observability.get_worker_client() is None
    constructor.assert_not_called()
    settings.langfuse_public_key = "test"
    settings.langfuse_secret_key = "test"
    settings.langfuse_base_url = "https://langfuse.invalid"
    observability._initialized = False
    assert observability.get_worker_client() is None
    assert observability.get_worker_client() is None
    constructor.assert_called_once()


def test_update_and_export_failure_do_not_change_result(
    tracing, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, exporter, _scores = tracing
    send = Mock(return_value=SpanExportResult.FAILURE)
    monkeypatch.setattr(exporter, "export", send)
    with use_client(client), observe("pr-review", review_id=str(uuid4())) as span:
        monkeypatch.setattr(span, "update", Mock(side_effect=ValueError(SENTINEL)))
        update(span, output={"status": "completed"})
    client.flush()
    send.assert_called_once()


async def test_pinecone_trace_distinguishes_unavailable_failed_and_empty(tracing) -> None:
    client, exporter, _scores = tracing
    store = PineconeVectorStore(Settings(pinecone_api_key=""))
    index = Mock()
    index.query.side_effect = [RuntimeError(SENTINEL), SimpleNamespace(matches=[])]
    store.get_index = Mock(side_effect=[None, index, index])
    with use_client(client), observe("pr-review", review_id=str(uuid4())):
        for _ in range(3):
            assert not await store.query_similar([0.12, 0.34], namespace=SENTINEL, top_k=2)
    client.flush()
    retrievals = [
        span for span in exporter.get_finished_spans() if span.name == "pinecone-similarity-search"
    ]
    statuses = [
        json.loads(span.attributes["langfuse.observation.output"])["status"] for span in retrievals
    ]
    assert statuses == ["unavailable", "failed", "success"]
    assert SENTINEL not in str([span.attributes for span in retrievals])


async def test_malformed_model_response_records_error(
    tracing,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, exporter, scores = tracing
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=SENTINEL))], usage=None
    )
    create = AsyncMock(return_value=response)
    monkeypatch.setattr(
        "server.domains.agents.runner.get_openai_client",
        lambda *_: SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        ),
    )
    with (
        use_client(client),
        pytest.raises(json.JSONDecodeError),
        observe("pr-review", review_id=str(uuid4())),
    ):
        await ReviewOrchestrator().run_pipeline(_context())
    scores.assert_not_called()
    client.flush()
    triage = next(span for span in exporter.get_finished_spans() if span.name == "triage")
    assert triage.attributes["langfuse.observation.level"] == "ERROR"
    assert SENTINEL not in str(
        [(span.attributes, span.events) for span in exporter.get_finished_spans()]
    )


async def test_github_post_observation_reports_actual_inline_count(
    tracing,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, exporter, _scores = tracing
    request = httpx.Request("POST", f"https://api.github.com/repos/{SENTINEL}/repo/pulls/2/reviews")
    send = AsyncMock(
        side_effect=[
            httpx.Response(201, json={"id": 1234}, request=request),
            httpx.Response(422, text=SENTINEL, request=request),
        ]
    )
    monkeypatch.setattr(
        "server.domains.github.comments.get_installation_token", AsyncMock(return_value=SENTINEL)
    )
    monkeypatch.setattr(httpx.AsyncClient, "post", send)
    review = Review(summary=SENTINEL)
    findings = [
        ReviewFinding(
            agent_name="style",
            severity="warning",
            file_path=SENTINEL,
            start_line=1,
            title=SENTINEL,
            description=SENTINEL,
        ),
        ReviewFinding(agent_name="style", severity="warning", title=SENTINEL, description=SENTINEL),
    ]
    with use_client(client), observe("pr-review", review_id=str(uuid4())):
        args = (1, SENTINEL, "repo", 2, "abc", review, findings)
        files = [GitHubFileChange(filename=SENTINEL, additions=1, patch="@@ -0,0 +1 @@\n+new")]
        assert await post_github_review(*args, files=files) == 1234
        with pytest.raises(httpx.HTTPStatusError):
            await post_github_review(*args, files=files)
    assert len(send.call_args.kwargs["json"]["comments"]) == 1
    client.flush()
    posting = [span for span in exporter.get_finished_spans() if span.name == "github-post-review"]
    assert SENTINEL not in str([(span.attributes, span.events) for span in posting])
    assert [
        json.loads(span.attributes["langfuse.observation.input"])["inline_comment_count"]
        for span in posting
    ] == [1, 1]
    assert [
        json.loads(span.attributes["langfuse.observation.output"])["status"] for span in posting
    ] == ["posted", "failed"]
