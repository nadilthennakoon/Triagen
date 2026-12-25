"""Regression coverage for GitHub review comment locations."""

from unittest.mock import AsyncMock

import httpx
import pytest

from server.domains.github import comments
from server.domains.github.schemas import GitHubFileChange
from server.domains.reviews.models import Review, ReviewFinding


async def test_posts_only_addressable_inline_comments(monkeypatch: pytest.MonkeyPatch) -> None:
    def finding(title: str, path: str, start: int, end: int | None = None) -> ReviewFinding:
        return ReviewFinding(
            agent_name="style",
            severity="warning",
            title=title,
            description=f"Details for {title}",
            file_path=path,
            start_line=start,
            end_line=end,
            code_snippet="replacement()",
        )

    files = [
        GitHubFileChange(
            filename="app.py",
            additions=2,
            deletions=1,
            patch="@@ -38,2 +38,3 @@\n context\n-old\n+new\n+another",
        ),
        GitHubFileChange(filename="no-patch.py"),
    ]
    findings = [
        finding("Valid single line", "app.py", 38),
        finding("Valid range", "app.py", 39, 40),
        finding("Outside diff", "app.py", 65),
        finding("Partly outside diff", "app.py", 40, 41),
        finding("File without patch", "no-patch.py", 1),
        finding("Unknown path", "unknown.py", 1),
    ]
    post = AsyncMock(return_value=httpx.Response(200, json={"id": 1234}))
    monkeypatch.setattr(comments, "get_installation_token", AsyncMock(return_value="test-token"))
    monkeypatch.setattr(httpx.AsyncClient, "post", post)

    review_id = await comments.post_github_review(
        1, "owner", "repo", 4, "head-sha", Review(), findings, files=files
    )
    assert review_id == 1234

    post.assert_awaited_once()
    payload = post.call_args.kwargs["json"]
    assert [
        {key: value for key, value in comment.items() if key != "body"}
        for comment in payload["comments"]
    ] == [
        {"path": "app.py", "line": 38, "side": "RIGHT"},
        {"path": "app.py", "line": 40, "side": "RIGHT", "start_line": 39, "start_side": "RIGHT"},
    ]
    assert "```suggestion" in payload["comments"][1]["body"]
    assert "```suggestion" not in payload["body"]
    for finding_in_summary in findings[2:]:
        assert finding_in_summary.description in payload["body"]
