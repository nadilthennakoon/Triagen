from __future__ import annotations

import json

from server.config import Settings
from server.domains.agents.aggregator import AggregatorAgent, _narrow_replacement_ranges
from server.domains.agents.base import AggregatorOutput, RawFinding
from server.domains.agents.orchestrator import _finding_anchor_counts
from server.domains.github.diff import numbered_patch
from server.domains.github.schemas import GitHubFileChange, PRDiffContext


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
    assert _finding_anchor_counts(findings, context) == {
        "valid": 2,
        "invalid": 4,
        "unverifiable": 2,
    }
    assert _finding_anchor_counts([], context) == {"valid": 0, "invalid": 0, "unverifiable": 0}
    assert "     4 | +new" in numbered_patch(file)
    assert "     5 |  context" in numbered_patch(file)
    assert "       | -removed" in numbered_patch(file)

    prompt = AggregatorAgent(settings=Settings()).build_user_prompt(
        context, agent_findings={"style": findings[:3]}
    )
    candidates = json.loads(prompt.split("```json\n", 1)[1].split("\n```", 1)[0])["style"]
    assert [item["inline_location_verified"] for item in candidates] == [True, True, False]
    assert "4 | +new" in candidates[0]["patch_excerpt"]
    assert "patch_excerpt" not in candidates[2]
    assert context.description in prompt
    assert "truncated.py" not in candidates[0]["patch_excerpt"]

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
