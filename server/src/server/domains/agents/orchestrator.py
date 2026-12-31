"""PullSense Server — Agents: Multi-agent pipeline orchestrator."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Coroutine, Sequence
from typing import Any

from server.config import Settings, get_settings
from server.domains.agents.aggregator import AggregatorAgent
from server.domains.agents.base import (
    AgentFindingList,
    AggregatorOutput,
    BaseAgent,
    RawFinding,
    TriageOutput,
)
from server.domains.agents.codebase_context import CodebaseContextAgent
from server.domains.agents.routing import SPECIALISTS, normalize_routes, routing_policy
from server.domains.agents.runner import AgentExecutionResult
from server.domains.agents.security import SecurityAgent
from server.domains.agents.style import StyleAgent
from server.domains.agents.test_coverage import TestCoverageAgent
from server.domains.agents.triage import TriageAgent
from server.domains.github.diff import range_on_right_side, right_side_lines
from server.domains.github.schemas import PRDiffContext
from server.domains.memory.schemas import MemoryContextBundle
from server.infrastructure import get_logger
from server.infrastructure.observability import observe, tracing_active, update

logger = get_logger(__name__)

ProgressCallback = Callable[[str, dict[str, Any]], Coroutine[Any, Any, None]]


CLASSIFICATIONS = frozenset({"small", "medium", "large", "critical"})
SEVERITIES = frozenset({"critical", "warning", "suggestion", "info"})


def _finding_anchor_counts(
    findings: Sequence[RawFinding], context: PRDiffContext
) -> dict[str, int]:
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


def _finding_summary(
    findings: Sequence[RawFinding], context: PRDiffContext
) -> list[dict[str, Any]]:
    ordinals = {file.filename: index for index, file in enumerate(context.files, start=1)}
    summary = []
    for finding in findings[:20]:
        agent_name = getattr(finding, "agent_name", None)
        summary.append(
            {
                "file_ordinal": ordinals.get(finding.file_path) if finding.file_path else None,
                "severity": finding.severity if finding.severity in SEVERITIES else "unknown",
                "source_agent": agent_name if agent_name in SPECIALISTS else None,
                "start_line": finding.start_line,
                "end_line": finding.end_line,
            }
        )
    return summary


class AgentTelemetry:
    """Telemetry data captured for an individual agent run."""

    def __init__(
        self,
        agent_name: str,
        model_used: str,
        status: str,
        duration_ms: int,
        input_tokens: int,
        output_tokens: int,
        raw_output: dict[str, Any] | None = None,
        error_message: str | None = None,
    ) -> None:
        self.agent_name = agent_name
        self.model_used = model_used
        self.status = status
        self.duration_ms = duration_ms
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.raw_output = raw_output
        self.error_message = error_message


class ReviewOrchestrationResult:
    """Comprehensive result of the multi-agent review workflow."""

    def __init__(
        self,
        triage: TriageOutput,
        aggregator_output: AggregatorOutput,
        agent_telemetries: list[AgentTelemetry],
        total_tokens: int,
        total_duration_ms: int,
        failed_specialists: int = 0,
        routing: dict[str, Any] | None = None,
    ) -> None:
        self.triage = triage
        self.aggregator_output = aggregator_output
        self.agent_telemetries = agent_telemetries
        self.total_tokens = total_tokens
        self.total_duration_ms = total_duration_ms
        self.failed_specialists = failed_specialists
        self.routing = routing or {}


class ReviewOrchestrator:
    """Orchestrates the multi-agent AI review workflow for a pull request."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self.triage_agent = TriageAgent(settings=self.settings)
        self.security_agent = SecurityAgent(settings=self.settings)
        self.style_agent = StyleAgent(settings=self.settings)
        self.test_coverage_agent = TestCoverageAgent(settings=self.settings)
        self.codebase_context_agent = CodebaseContextAgent(settings=self.settings)
        self.aggregator_agent = AggregatorAgent(settings=self.settings)

    async def run_pipeline(
        self,
        context: PRDiffContext,
        memory_bundle: MemoryContextBundle | None = None,
        rag_snippets: list[str] | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> ReviewOrchestrationResult:
        """Execute the multi-stage review pipeline: Triage -> Parallel Agents -> Aggregator."""
        with observe("review-pipeline", "chain") as pipeline:
            return await self._run_pipeline(
                context, memory_bundle, rag_snippets, on_progress, pipeline
            )

    async def _run_pipeline(
        self,
        context: PRDiffContext,
        memory_bundle: MemoryContextBundle | None,
        rag_snippets: list[str] | None,
        on_progress: ProgressCallback | None,
        pipeline: Any,
    ) -> ReviewOrchestrationResult:
        start_time = time.perf_counter()
        telemetries: list[AgentTelemetry] = []

        # ── Step 1: Triage Assessment ────────────────────────────────
        if on_progress:
            await on_progress("review.triaging", {"stage": "triaging"})

        policy = routing_policy(context, has_context=bool(memory_bundle or rag_snippets))
        triage_output, triage_exec = await self._run_agent(
            self.triage_agent, context, policy=policy
        )
        telemetries.append(
            AgentTelemetry(
                agent_name="triage",
                model_used=self.triage_agent.model_name,
                status="completed",
                duration_ms=triage_exec.duration_ms,
                input_tokens=triage_exec.input_tokens,
                output_tokens=triage_exec.output_tokens,
                raw_output=triage_exec.parsed_json,
            )
        )

        if on_progress:
            await on_progress(
                "review.triaged",
                {
                    "stage": "triaged",
                    "classification": triage_output.classification,
                    "risk_score": triage_output.risk_score,
                    "recommended_agents": triage_output.recommended_agents,
                },
            )

        # ── Step 2: Parallel Review Agents ───────────────────────────
        recommended = triage_output.recommended_agents
        raw = triage_exec.parsed_json
        _, valid = normalize_routes(raw.get("recommended_agents"))
        required = set(policy.required)
        fallback_reason = None
        if "recommended_agents" not in raw:
            fallback_reason = "missing_recommendations"
        elif not valid:
            fallback_reason = "invalid_recommendations"
        elif policy.incomplete:
            fallback_reason = "incomplete_file_list"
        elif required.difference(recommended):
            fallback_reason = "missing_required_routes"
        if policy.incomplete and not required.difference({"codebase_context"}) and not recommended:
            required.update(("security", "style", "test_coverage"))
        active_agents = required.union(recommended)
        selected = [
            agent
            for agent in (
                self.security_agent,
                self.style_agent,
                self.test_coverage_agent,
                self.codebase_context_agent,
            )
            if agent.name in active_agents
        ]
        routing = {
            "recommended_agents": recommended,
            "required_agents": list(policy.required),
            "added_agents": [
                name for name in SPECIALISTS if name in active_agents and name not in recommended
            ],
            "dispatched_agents": [agent.name for agent in selected],
            "used_fallback": fallback_reason is not None,
            "fallback_reason": fallback_reason,
        }
        update(pipeline, metadata=routing)

        results = await asyncio.gather(
            *(
                self._run_review_agent(agent, context, on_progress, memory_bundle, rag_snippets)
                for agent in selected
            ),
            return_exceptions=True,
        )

        collected_findings: dict[str, list[RawFinding]] = {}
        failed_specialists = 0
        for res in results:
            if isinstance(res, Exception):
                failed_specialists += 1
                logger.error("review_agent_failed", error_type=type(res).__name__)
                continue
            if isinstance(res, BaseException):
                raise res

            agent_name, findings, exec_res = res
            collected_findings[agent_name] = findings
            telemetries.append(
                AgentTelemetry(
                    agent_name=agent_name,
                    model_used=self.settings.openai_fast_model,
                    status="completed",
                    duration_ms=exec_res.duration_ms,
                    input_tokens=exec_res.input_tokens,
                    output_tokens=exec_res.output_tokens,
                    raw_output=exec_res.parsed_json,
                )
            )

        # ── Step 3: Aggregation ──────────────────────────────────────
        if on_progress:
            await on_progress("review.aggregating", {"stage": "aggregating"})

        update(pipeline, output={"failed_specialists": failed_specialists})
        aggregator_output, aggregator_exec = await self._run_agent(
            self.aggregator_agent,
            context,
            triage=triage_output,
            agent_findings=collected_findings,
        )

        telemetries.append(
            AgentTelemetry(
                agent_name="aggregator",
                model_used=self.aggregator_agent.model_name,
                status="completed",
                duration_ms=aggregator_exec.duration_ms,
                input_tokens=aggregator_exec.input_tokens,
                output_tokens=aggregator_exec.output_tokens,
                raw_output=aggregator_exec.parsed_json,
            )
        )

        total_duration_ms = int((time.perf_counter() - start_time) * 1000)
        total_tokens = sum(t.input_tokens + t.output_tokens for t in telemetries)

        return ReviewOrchestrationResult(
            triage=triage_output,
            aggregator_output=aggregator_output,
            agent_telemetries=telemetries,
            total_tokens=total_tokens,
            total_duration_ms=total_duration_ms,
            failed_specialists=failed_specialists,
            routing=routing,
        )

    async def _run_review_agent(
        self,
        agent: BaseAgent[AgentFindingList],
        context: PRDiffContext,
        on_progress: ProgressCallback | None = None,
        memory_bundle: MemoryContextBundle | None = None,
        rag_snippets: list[str] | None = None,
    ) -> tuple[str, list[RawFinding], AgentExecutionResult]:
        agent_name = agent.name
        if on_progress:
            await on_progress(f"agent.{agent_name}.started", {"agent": agent_name})

        if agent_name == "codebase_context":
            finding_list, exec_result = await self._run_agent(
                agent, context, memory_bundle=memory_bundle, rag_snippets=rag_snippets
            )
        else:
            finding_list, exec_result = await self._run_agent(agent, context)

        if on_progress:
            await on_progress(
                f"agent.{agent_name}.completed",
                {"agent": agent_name, "findings_count": len(finding_list.findings)},
            )

        return agent_name, finding_list.findings, exec_result

    async def _run_agent[T: (TriageOutput, AgentFindingList, AggregatorOutput)](
        self, agent: BaseAgent[T], context: PRDiffContext, **kwargs: Any
    ) -> tuple[T, AgentExecutionResult]:
        if not tracing_active():
            return await agent.run(context, **kwargs)

        trace_input: dict[str, Any] = {
            "model": agent.model_name,
            "changed_files": context.changed_files_count,
            "additions": context.additions,
            "deletions": context.deletions,
        }
        if agent.name == "codebase_context":
            memory = kwargs.get("memory_bundle")
            trace_input["memory_counts"] = {
                "organization": len(memory.org_memories) if memory else 0,
                "repository": len(memory.repo_memories) if memory else 0,
                "developer": len(memory.developer_memories) if memory else 0,
            }
            trace_input["rag_snippet_count"] = min(5, len(kwargs.get("rag_snippets") or []))
        if agent.name == "aggregator":
            trace_input["findings_by_agent"] = {
                name: len(findings) for name, findings in kwargs["agent_findings"].items()
            }

        with observe(agent.name, "agent", input=trace_input) as observation:
            output, execution = await agent.run(context, **kwargs)
            if observation is not None:
                self._record_agent_output(observation, output, context)
            return output, execution

    @staticmethod
    def _record_agent_output(
        observation: Any,
        output: TriageOutput | AgentFindingList | AggregatorOutput,
        context: PRDiffContext,
    ) -> None:
        if isinstance(output, TriageOutput):
            update(
                observation,
                output={
                    "classification": output.classification
                    if output.classification in CLASSIFICATIONS
                    else "unknown",
                    "risk_score": output.risk_score,
                    "recommended_agents": [
                        name for name in output.recommended_agents[:20] if name in SPECIALISTS
                    ],
                    "unknown_routes": sum(
                        name not in SPECIALISTS for name in output.recommended_agents
                    ),
                },
            )
            return

        trace_output: dict[str, Any] = {
            "findings": _finding_summary(output.findings, context),
            "findings_count": len(output.findings),
        }
        if isinstance(output, AggregatorOutput):
            anchors = _finding_anchor_counts(output.findings, context)
            distinct_findings = {finding.model_dump_json() for finding in output.findings}
            trace_output.update(
                summary_present=bool(output.summary.strip()),
                summary_length=len(output.summary),
                exact_duplicate_count=len(output.findings) - len(distinct_findings),
                anchor_counts=anchors,
            )
        update(observation, output=trace_output)
