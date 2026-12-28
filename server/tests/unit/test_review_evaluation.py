from __future__ import annotations

import asyncio
import io
import json
import runpy
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from server.config import Settings
from server.domains.agents.aggregator import AggregatorAgent, _narrow_replacement_ranges
from server.domains.agents.base import AgentFindingList, AggregatorOutput, RawFinding, TriageOutput
from server.domains.agents.evaluation import (
    agent_output_valid,
    finding_anchor_counts,
    triage_route_valid,
)
from server.domains.agents.orchestrator import ReviewOrchestrationResult
from server.domains.github.diff import numbered_patch
from server.domains.github.schemas import GitHubFileChange, PRDiffContext


def test_agent_output_and_routing_checks() -> None:
    triage = TriageOutput(
        classification="medium",
        summary="A small change",
        risk_score=3,
        recommended_agents=["tests"],
    )
    assert agent_output_valid(triage)
    assert triage_route_valid(triage)
    assert not triage_route_valid(triage.model_copy(update={"recommended_agents": ["unsupported"]}))
    assert triage_route_valid(triage.model_copy(update={"recommended_agents": []}))
    assert not agent_output_valid(triage.model_copy(update={"risk_score": 11}))
    assert not agent_output_valid(TriageOutput())

    finding = RawFinding(
        severity="warning", title="Add coverage", description="Check the boundary."
    )
    assert agent_output_valid(AgentFindingList(findings=[finding]))
    assert agent_output_valid(AgentFindingList(findings=[]))
    assert not agent_output_valid(AgentFindingList())
    assert not agent_output_valid(
        AgentFindingList(
            findings=[
                finding.model_copy(update={"severity": "high"}),
            ]
        )
    )
    assert not agent_output_valid(
        AgentFindingList(
            findings=[
                RawFinding(title="Add coverage", description="Check the boundary."),
            ]
        )
    )
    assert not agent_output_valid(AggregatorOutput(summary=" ", findings=[]))


def test_finding_anchors_use_right_side_and_conclusive_evidence() -> None:
    file = GitHubFileChange(
        filename="example.py",
        additions=1,
        deletions=1,
        patch="@@ -4,2 +4,2 @@\n-old\n+new\n context\n@@ -9 +9,0 @@\n-removed",
    )
    # The second deletion is outside the first hunk. Use its count for completeness.
    file.deletions = 2
    unknown = GitHubFileChange(filename="unknown.py", additions=5, patch=None)
    truncated = GitHubFileChange(
        filename="truncated.py", additions=5, patch="@@ -0,0 +1,5 @@\n+one"
    )
    context = PRDiffContext(
        repo_full_name="demo/repo",
        pr_number=1,
        title="Synthetic",
        description="",
        author="demo",
        base_branch="main",
        head_branch="change",
        head_sha="a" * 40,
        additions=11,
        deletions=2,
        changed_files_count=3,
        files=[file, unknown, truncated],
    )
    findings = [
        RawFinding(
            file_path=path, start_line=start, end_line=end, title="Title", description="Details"
        )
        for path, start, end in (
            ("example.py", 4, 4),
            ("example.py", 5, None),
            ("example.py", 5, 6),
            ("example.py", 9, None),
            ("example.py", 5, 4),
            ("missing.py", 1, None),
            ("unknown.py", 1, None),
            ("truncated.py", 3, None),
            (None, None, None),
        )
    ]
    assert finding_anchor_counts(findings, context) == {"valid": 2, "invalid": 4, "unverifiable": 2}
    assert finding_anchor_counts([], context) == {"valid": 0, "invalid": 0, "unverifiable": 0}
    assert "     4 | +new" in numbered_patch(file)
    assert "     5 |  context" in numbered_patch(file)
    assert "       | -removed" in numbered_patch(file)

    prompt = AggregatorAgent(settings=Settings()).build_user_prompt(
        context, agent_findings={"style": findings[:3]}
    )
    candidates = json.loads(prompt.split("```json\n", 1)[1].split("\n```", 1)[0])["style"]
    assert [item["inline_location_verified"] for item in candidates] == [True, True, False]

    output = AggregatorOutput.model_validate(
        {
            "findings": [
                {
                    "file_path": "example.py",
                    "start_line": 4,
                    "end_line": 5,
                    "title": "Narrow this",
                    "description": "Details",
                    "code_snippet": "new\n    replacement",
                },
                {
                    "file_path": "example.py",
                    "start_line": 4,
                    "end_line": 5,
                    "title": "Keep this",
                    "description": "Details",
                    "code_snippet": "new",
                },
            ]
        }
    )
    _narrow_replacement_ranges(output, context)
    narrowed, deletion = output.findings
    assert (narrowed.start_line, narrowed.end_line, narrowed.code_snippet) == (
        5,
        5,
        "    replacement",
    )
    assert (deletion.start_line, deletion.end_line, deletion.code_snippet) == (4, 5, "new")


def test_manual_experiment_runs_only_checked_in_snapshots(monkeypatch: pytest.MonkeyPatch) -> None:
    server_dir = Path(__file__).resolve().parents[2]
    module = runpy.run_path(str(server_dir / "scripts" / "run_review_experiment.py"))
    fixtures = json.loads((server_dir / "evals" / "pr_review_v1.json").read_text(encoding="utf-8"))
    assert len(fixtures) == 6
    items = [SimpleNamespace(**fixture) for fixture in fixtures]
    mock_pipeline = AsyncMock(
        return_value=ReviewOrchestrationResult(
            TriageOutput(), AggregatorOutput(summary="Synthetic result", findings=[]), [], 0, 1
        )
    )
    monkeypatch.setattr(
        "server.domains.agents.orchestrator.ReviewOrchestrator.run_pipeline", mock_pipeline
    )

    def run_dataset(*, task, evaluators, max_concurrency, **_kwargs):
        assert max_concurrency == 1
        results = []
        for item in items:
            output = asyncio.run(task(item=item))
            evaluations = evaluators[0](output=output, expected_output=item.expected_output)
            results.append(SimpleNamespace(output=output, evaluations=evaluations))
        assert results[0].evaluations[0].value is True
        assert results[1].evaluations[0].value == 0.0
        return SimpleNamespace(item_results=results, format=lambda: "\U0001f4a1 Mocked baseline")

    dataset = SimpleNamespace(items=items, run_experiment=Mock(side_effect=run_dataset))
    client = MagicMock()
    client.get_dataset.return_value = dataset
    version = datetime(2026, 1, 1, tzinfo=UTC)
    options = {"dataset_version": version, "label": "baseline", "commit": "abcdef123456"}
    with io.BytesIO() as output, io.TextIOWrapper(output, encoding="cp1252") as console:
        with monkeypatch.context() as windows_console:
            windows_console.setattr(sys, "stdout", console)
            assert module["run_experiment"](client, Settings(), **options) == 0
        console.flush()
        assert b"Mocked baseline" in output.getvalue()
    client.get_dataset.assert_called_once_with("triagen-pr-review-v1", version=version)
    assert mock_pipeline.await_count == 6
    assert dataset.run_experiment.call_args.kwargs["metadata"]["git_commit"] == options["commit"]

    items[0].input = {"pr_context": {"raw_diff": "unexpected source"}}
    with pytest.raises(ValueError, match="checked-in synthetic"):
        module["run_experiment"](client, Settings(), **options)
    dataset.run_experiment.assert_called_once()
