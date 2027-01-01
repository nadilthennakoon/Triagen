"""PullSense Server — Agents: Triage Agent."""

from __future__ import annotations

from typing import Any

from server.domains.agents.base import BaseAgent, TriageOutput
from server.domains.agents.routing import RoutingPolicy, normalize_routes, routing_policy
from server.domains.github.schemas import PRDiffContext


class TriageAgent(BaseAgent[TriageOutput]):
    """Triage Agent that classifies PR scope, risk, and recommends review agents."""

    name: str = "triage"
    system_prompt_filename: str = "triage.md"
    temperature: float = 0.1

    def build_user_prompt(self, context: PRDiffContext, **kwargs: Any) -> str:
        policy: RoutingPolicy = kwargs.get("policy") or routing_policy(context)
        files_summary = "\n".join(
            f"- {f.filename} ({f.status}: +{f.additions}/-{f.deletions})"
            for f in context.files[:50]
        )

        return f"""
# Pull Request Metadata
- **Repository:** {context.repo_full_name}
- **PR #{context.pr_number}:** {context.title}
- **Author:** {context.author}
- **Branches:** {context.base_branch} <- {context.head_branch}
- **Total Lines Changed:** +{context.additions} / -{context.deletions}
- **Changed Files Count:** {context.changed_files_count}

## Description
{context.description or "No description provided."}

## Routing signals from the full file list
- Categories: {", ".join(policy.categories) or "unknown"}
- Minimum specialists: {list(policy.required)}
- Incomplete file list: {policy.incomplete}

## Modified Files (first 50)
{files_summary}

## Sample Diff Excerpt (first 5,000 characters)
```diff
{context.raw_diff[:5000]}
```

Return the classification, risk score, and all applicable specialists.
Include every minimum specialist even if its file is outside the sample.
"""

    def parse_output(self, parsed_json: dict[str, Any]) -> TriageOutput:
        data = parsed_json.copy()
        if "recommended_agents" in data:
            data["recommended_agents"], _ = normalize_routes(data["recommended_agents"])
        return TriageOutput.model_validate(data)
