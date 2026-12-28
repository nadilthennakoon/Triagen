"""Deterministic checks on the outputs that Triagen already produces."""

from __future__ import annotations

from collections.abc import Sequence

from server.domains.agents.base import AgentFindingList, AggregatorOutput, RawFinding, TriageOutput
from server.domains.github.diff import range_on_right_side, right_side_lines
from server.domains.github.schemas import PRDiffContext

CLASSIFICATIONS = frozenset({"small", "medium", "large", "critical"})
SEVERITIES = frozenset({"critical", "warning", "suggestion", "info"})
SPECIALISTS = frozenset({"security", "style", "test_coverage", "codebase_context"})
ROUTES = SPECIALISTS | {"tests"}


def agent_output_valid(output: TriageOutput | AgentFindingList | AggregatorOutput) -> bool:
    if isinstance(output, TriageOutput):
        fields = {"classification", "summary", "risk_score", "recommended_agents"}
        return (
            fields <= output.model_fields_set
            and output.classification in CLASSIFICATIONS
            and bool(output.summary.strip())
            and 1 <= output.risk_score <= 10
        )
    if isinstance(output, AggregatorOutput) and not output.summary.strip():
        return False
    return "findings" in output.model_fields_set and all(
        "severity" in finding.model_fields_set
        and finding.severity in SEVERITIES
        and bool(finding.title.strip())
        and bool(finding.description.strip())
        for finding in output.findings
    )


def triage_route_valid(output: TriageOutput) -> bool:
    return "recommended_agents" in output.model_fields_set and ROUTES.issuperset(
        output.recommended_agents
    )


def finding_anchor_counts(findings: Sequence[RawFinding], context: PRDiffContext) -> dict[str, int]:
    files = {file.filename: file for file in context.files}
    patches: dict[str, tuple[set[int], bool]] = {}
    counts = {"valid": 0, "invalid": 0, "unverifiable": 0}
    for finding in findings:
        start = finding.start_line
        end = finding.end_line
        if start is None and end is None:
            continue
        path = finding.file_path
        if (
            path is None
            or path not in files
            or start is None
            or start < 1
            or (end is not None and end < start)
        ):
            counts["invalid"] += 1
            continue
        if path not in patches:
            patches[path] = right_side_lines(files[path])
        lines, complete = patches[path]
        if range_on_right_side(lines, start, end if end is not None else start):
            counts["valid"] += 1
        else:
            counts["invalid" if complete else "unverifiable"] += 1
    return counts
