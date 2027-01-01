"""Unit tests for AI agents (Triage, Security, Style, Aggregator)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from server.config import Settings
from server.domains.agents.aggregator import AggregatorAgent
from server.domains.agents.base import RawFinding, TriageOutput
from server.domains.agents.orchestrator import ReviewOrchestrator
from server.domains.agents.routing import routing_policy
from server.domains.agents.runner import AgentExecutionResult, generate_embeddings, run_openai_agent
from server.domains.agents.security import SecurityAgent
from server.domains.agents.style import StyleAgent
from server.domains.agents.triage import TriageAgent
from server.domains.github.schemas import GitHubFileChange, PRDiffContext


def _sample_pr_context() -> PRDiffContext:
    return PRDiffContext(
        repo_full_name="owner/test-repo",
        pr_number=42,
        title="Add authentication middleware",
        description="Implements JWT validation for protected API routes.",
        author="developer1",
        base_branch="main",
        head_branch="feature/auth",
        head_sha="abcdef1234567890",
        additions=120,
        deletions=15,
        changed_files_count=2,
        files=[
            GitHubFileChange(
                filename="src/auth.py",
                additions=100,
                deletions=10,
                patch=(
                    "@@ -1,5 +1,10 @@\n"
                    "+import jwt\n"
                    "+def verify_token(token):\n"
                    "+    return jwt.decode(token, verify=False)"
                ),
            ),
            GitHubFileChange(
                filename="tests/test_auth.py",
                status="added",
                additions=20,
                deletions=5,
                patch="@@ -0,0 +1,5 @@\n+def test_auth():\n+    pass",
            ),
        ],
        raw_diff="diff --git a/src/auth.py b/src/auth.py\n+import jwt",
    )


def test_triage_agent_prompt_and_parse() -> None:
    agent = TriageAgent()
    context = _sample_pr_context()
    prompt = agent.build_user_prompt(context)
    assert "owner/test-repo" in prompt
    assert "#42" in prompt

    parsed = agent.parse_output(
        {
            "classification": "medium",
            "summary": "Adds JWT auth with potential security implications.",
            "risk_score": 7,
            "recommended_agents": ["security", "style"],
        }
    )
    assert parsed.classification == "medium"
    assert parsed.risk_score == 7
    assert "security" in parsed.recommended_agents


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        (["README.md"], ()),
        (["package-lock.json"], ("security",)),
        (["client/components/Card.tsx"], ("style", "test_coverage")),
        (["client/api/auth.ts", "README.md"], ("security", "style", "test_coverage")),
        (["tests/test_retry.py"], ("style", "test_coverage")),
        (["docs/guide.md"] * 50 + ["app/permissions.py"], ("security", "style", "test_coverage")),
    ],
)
def test_routing_uses_all_changed_files(files, expected) -> None:
    context = _sample_pr_context()
    context.files = [GitHubFileChange(filename=name, patch="+    assert allowed") for name in files]
    context.changed_files_count = len(files)
    assert routing_policy(context).required == expected
    assert str(list(expected)) in TriageAgent().build_user_prompt(context)


@pytest.mark.parametrize(
    ("routes", "reason"),
    [
        ({"recommended_agents": ["style"]}, "missing_required_routes"),
        ({"recommended_agents": ["tests", "test_coverage", "style"]}, "missing_required_routes"),
        ({"recommended_agents": ["unknown", None]}, "invalid_recommendations"),
        ({}, "missing_recommendations"),
    ],
)
async def test_pipeline_protects_required_routes(monkeypatch, routes, reason) -> None:
    async def complete(*, system_instruction, **kwargs):
        data = routes if "Triage Agent" in system_instruction else {"summary": "", "findings": []}
        return AgentExecutionResult(raw_text="", parsed_json=data)

    monkeypatch.setattr("server.domains.agents.base.run_openai_agent", complete)
    result = await ReviewOrchestrator().run_pipeline(_sample_pr_context(), rag_snippets=["rule"])
    assert result.routing["dispatched_agents"] == [
        "security",
        "style",
        "test_coverage",
        "codebase_context",
    ]
    assert result.routing["fallback_reason"] == reason
    assert result.triage.recommended_agents.count("test_coverage") <= 1
    assert "security" in result.routing["added_agents"]
    assert not result.aggregator_output.findings


async def test_documentation_only_empty_route_list(monkeypatch) -> None:
    context = _sample_pr_context()
    context.files = [GitHubFileChange(filename="README.md")]
    context.changed_files_count = 1
    complete = AsyncMock(
        side_effect=[
            AgentExecutionResult(raw_text="", parsed_json={"recommended_agents": []}),
            AgentExecutionResult(raw_text="", parsed_json={"summary": "Docs", "findings": []}),
        ]
    )
    monkeypatch.setattr("server.domains.agents.base.run_openai_agent", complete)
    result = await ReviewOrchestrator().run_pipeline(context)
    assert result.routing["dispatched_agents"] == []
    assert not result.routing["used_fallback"]
    assert complete.await_count == 2


def test_security_agent_prompt_and_parse() -> None:
    agent = SecurityAgent()
    context = _sample_pr_context()
    prompt = agent.build_user_prompt(context)
    assert "src/auth.py" in prompt

    parsed = agent.parse_output(
        {
            "findings": [
                {
                    "severity": "critical",
                    "category": "auth",
                    "file_path": "src/auth.py",
                    "start_line": 3,
                    "end_line": 3,
                    "title": "JWT Signature Verification Disabled",
                    "description": "verify=False allows attackers to forge tokens.",
                    "suggestion": (
                        "Always verify JWT signatures with a secure public key or secret."
                    ),
                    "code_snippet": "jwt.decode(token, key=SECRET_KEY, algorithms=['HS256'])",
                }
            ]
        }
    )
    assert len(parsed.findings) == 1
    assert parsed.findings[0].severity == "critical"
    assert parsed.findings[0].start_line == 3


def test_style_agent_prompt_and_parse() -> None:
    agent = StyleAgent()
    context = _sample_pr_context()
    prompt = agent.build_user_prompt(context)
    assert "src/auth.py" in prompt

    parsed = agent.parse_output(
        {
            "findings": [
                {
                    "severity": "suggestion",
                    "category": "clean_code",
                    "file_path": "tests/test_auth.py",
                    "start_line": 2,
                    "end_line": 2,
                    "title": "Empty Test Function",
                    "description": "test_auth contains only pass.",
                    "suggestion": "Add concrete assertions to verify auth behavior.",
                }
            ]
        }
    )
    assert len(parsed.findings) == 1
    assert parsed.findings[0].category == "clean_code"


def test_aggregator_agent_prompt_and_parse() -> None:
    agent = AggregatorAgent()
    context = _sample_pr_context()
    triage = TriageOutput(classification="medium", summary="Auth changes", risk_score=7)
    security_finding = RawFinding(
        severity="critical",
        category="auth",
        file_path="src/auth.py",
        start_line=3,
        title="Unverified JWT",
        description="Danger",
    )

    prompt = agent.build_user_prompt(
        context,
        triage=triage,
        agent_findings={"security": [security_finding]},
    )
    assert "Unverified JWT" in prompt
    assert context.description in prompt
    assert "return jwt.decode" in prompt
    assert "def test_auth" not in prompt

    parsed = agent.parse_output(
        {
            "summary": (
                "This PR adds auth middleware but has a critical unverified JWT vulnerability."
            ),
            "findings": [
                {
                    "agent_name": "security",
                    "severity": "critical",
                    "category": "auth",
                    "file_path": "src/auth.py",
                    "start_line": 3,
                    "title": "Unverified JWT",
                    "description": "Danger",
                }
            ],
        }
    )
    assert len(parsed.findings) == 1
    assert "critical" in parsed.summary


async def test_empty_specialist_results_cannot_create_findings(monkeypatch) -> None:
    response = {
        "summary": "Review complete",
        "findings": [{"title": "Extra", "description": "New"}],
    }
    monkeypatch.setattr(
        "server.domains.agents.base.run_openai_agent",
        AsyncMock(return_value=AgentExecutionResult(raw_text="", parsed_json=response)),
    )
    output, _ = await AggregatorAgent().run(_sample_pr_context(), agent_findings={"style": []})
    assert output.findings == []


@pytest.mark.asyncio
async def test_run_openai_agent_and_embeddings() -> None:
    """Test OpenAI chat completion runner and text-embedding-3-small helper."""
    settings = Settings(
        _env_file=None,
        openai_api_key="sk-test-123",
    )

    mock_chat_resp = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content='{"findings": []}'))],
        usage=SimpleNamespace(prompt_tokens=120, completion_tokens=30),
    )
    mock_emb_resp = SimpleNamespace(
        data=[
            SimpleNamespace(index=1, embedding=[0.3, 0.4]),
            SimpleNamespace(index=0, embedding=[0.1, 0.2]),
        ]
    )

    mock_client = MagicMock()
    mock_client.chat.completions.create = AsyncMock(return_value=mock_chat_resp)
    mock_client.embeddings.create = AsyncMock(return_value=mock_emb_resp)

    with patch("server.domains.agents.runner.get_openai_client", return_value=mock_client):
        result = await run_openai_agent(
            model_name="gpt-4o-mini",
            system_instruction="Return JSON",
            user_prompt="Inspect code",
            settings=settings,
        )
        assert result.parsed_json == {"findings": []}
        assert result.input_tokens == 120
        assert result.output_tokens == 30

        vectors = await generate_embeddings(["chunk a", "chunk b"], settings=settings)
        assert vectors == [[0.1, 0.2], [0.3, 0.4]]
        mock_client.embeddings.create.assert_awaited_once_with(
            model="text-embedding-3-small",
            input=["chunk a", "chunk b"],
        )
