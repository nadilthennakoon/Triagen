"""PullSense Server — Agents: Aggregator Agent."""

from __future__ import annotations

import json
from itertools import takewhile
from typing import Any

from server.config import Settings, get_settings
from server.domains.agents.base import (
    AggregatorOutput,
    BaseAgent,
    RawFinding,
    TriageOutput,
)
from server.domains.agents.runner import AgentExecutionResult
from server.domains.github.diff import range_on_right_side, right_side_lines, right_side_source
from server.domains.github.schemas import PRDiffContext


def _narrow_replacement_ranges(output: AggregatorOutput, context: PRDiffContext) -> None:
    """Trim unchanged edges when the patch verifies the entire replacement range."""
    files = {file.filename: file for file in context.files}
    source_by_path: dict[str, dict[int, str]] = {}
    for finding in output.findings:
        start, end = finding.start_line, finding.end_line
        path = finding.file_path
        if (
            start is None
            or end is None
            or start >= end
            or not finding.code_snippet
            or path is None
            or path not in files
        ):
            continue
        if path not in source_by_path:
            source_by_path[path] = right_side_source(files[path])
        source = source_by_path[path]
        if not range_on_right_side(set(source), start, end):
            continue

        original = [source[line] for line in range(start, end + 1)]
        replacement = finding.code_snippet.splitlines()
        prefix = sum(
            1
            for _ in takewhile(
                lambda pair: pair[0] == pair[1], zip(original, replacement, strict=False)
            )
        )
        original, replacement = original[prefix:], replacement[prefix:]
        suffix = sum(
            1
            for _ in takewhile(
                lambda pair: pair[0] == pair[1],
                zip(reversed(original), reversed(replacement), strict=False),
            )
        )
        if prefix + suffix and suffix < min(len(original), len(replacement)):
            finding.start_line = start + prefix
            finding.end_line = end - suffix
            finding.code_snippet = "\n".join(replacement[: len(replacement) - suffix])


class AggregatorAgent(BaseAgent[AggregatorOutput]):
    """Aggregator Agent (OpenAI Pro) that synthesizes and prioritizes findings."""

    name: str = "aggregator"
    system_prompt_filename: str = "aggregator.md"
    temperature: float = 0.2

    def __init__(self, model_name: str | None = None, settings: Settings | None = None) -> None:
        settings = settings or get_settings()
        # Aggregator uses OpenAI reasoning/pro model by default for complex synthesis
        pro_model = model_name or settings.openai_pro_model
        super().__init__(model_name=pro_model, settings=settings)

    def build_user_prompt(
        self,
        context: PRDiffContext,
        triage: TriageOutput | None = None,
        agent_findings: dict[str, list[RawFinding]] | None = None,
        **kwargs: Any,
    ) -> str:
        agent_findings = agent_findings or {}
        referenced_paths = {f.file_path for findings in agent_findings.values() for f in findings}
        commentable_lines = {
            file.filename: right_side_lines(file)[0]
            for file in context.files
            if file.filename in referenced_paths
        }
        findings_payload = {}
        for agent_name, findings in agent_findings.items():
            candidates = []
            for finding in findings:
                lines = commentable_lines.get(finding.file_path or "")
                start = finding.start_line
                end = finding.end_line if finding.end_line is not None else start
                verified = (
                    lines is not None
                    and start is not None
                    and end is not None
                    and range_on_right_side(lines, start, end)
                )
                candidates.append({**finding.model_dump(), "inline_location_verified": verified})
            findings_payload[agent_name] = candidates

        if triage:
            triage_info = (
                f"Classification: {triage.classification}, Risk Score: {triage.risk_score}/10\n"
                f"Summary: {triage.summary}"
            )
        else:
            triage_info = "Standard review"

        return f"""
# Pull Request to Finalize: #{context.pr_number} - {context.title}
Repository: {context.repo_full_name}
Author: {context.author}
Lines: +{context.additions} / -{context.deletions} in {context.changed_files_count} files

## Triage Assessment
{triage_info}

## Findings from Specialized Agents
```json
{json.dumps(findings_payload, indent=2)}
```

De-duplicate, prioritize, and produce the final synthesized review with executive summary.
"""

    def parse_output(self, parsed_json: dict[str, Any]) -> AggregatorOutput:
        return AggregatorOutput.model_validate(parsed_json)

    async def run(
        self, context: PRDiffContext, **kwargs: Any
    ) -> tuple[AggregatorOutput, AgentExecutionResult]:
        output, execution = await super().run(context, **kwargs)
        _narrow_replacement_ranges(output, context)
        return output, execution
