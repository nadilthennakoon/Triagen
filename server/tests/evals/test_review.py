"""Offline PR reviews with trace-level and per-agent DeepEval metrics."""

import asyncio
import hashlib
import json
import os
from contextlib import ExitStack
from unittest.mock import patch

import pytest

if os.getenv("TRIAGEN_RUN_EVALS") != "1":
    pytest.skip(
        "Use the explicit DeepEval command in tests/evals/README.md", allow_module_level=True
    )

from deepeval import assert_test
from deepeval.confident.api import is_confident
from deepeval.dataset import Golden
from deepeval.models import OpenAIModel
from deepeval.tracing import observe, update_current_span, update_current_trace
from deepeval.utils import get_is_running_deepeval
from pydantic import ValidationError

from server.config import Settings
from server.domains.agents.base import AggregatorOutput, RawFinding, TriageOutput
from server.domains.agents.orchestrator import ReviewOrchestrator

from .dataset import DATASET, HOLDOUT, SPECIALISTS, Reference, ReviewInput, planned_cases
from .metrics import GENERATOR, JUDGE, Routing, finding_metrics, make_judge

SELECTED_DATASET = HOLDOUT if os.getenv("TRIAGEN_EVAL_HOLDOUT") == "1" else DATASET


def cases():
    selection = os.getenv("TRIAGEN_EVAL_SELECTION")
    selected = set(json.loads(selection)) if selection else None
    for golden, target in planned_cases(SELECTED_DATASET):
        if selected is None or f"{golden.name}/{target}" in selected:
            yield pytest.param(golden, target, id=f"{golden.name}-{target}")


def fixed_findings(reference: Reference) -> dict[str, list[RawFinding]]:
    """Give the Aggregator a repeatable mixture of supported, repeated and weak claims."""
    candidates = {name: [] for name in SPECIALISTS}
    for issue in reference.issues:
        candidates[issue.agent].append(
            RawFinding(
                title=issue.title,
                description=issue.evidence,
                severity=issue.severity,
                file_path=issue.file_path,
                start_line=issue.start_line,
                end_line=issue.end_line,
            )
        )
    if reference.issues:
        first = reference.issues[0]
        other = "style" if first.agent != "style" else "security"
        candidates[other].append(candidates[first.agent][0].model_copy())
    candidates["style"].append(
        RawFinding(title="Add more comments", description="More comments might help readers.")
    )
    return candidates


def observed_run(agent, change: ReviewInput, reference: Reference, judge: OpenAIModel, target: str):
    """Instrument one instance in the test process, including parallel specialist calls."""
    original = agent.run
    name = agent.name

    @observe(type="agent")
    async def run(context, **kwargs):
        update_current_span(
            name=name, input=change.model_dump_json(), metadata={"model": agent.model_name}
        )
        try:
            output, execution = await original(context, **kwargs)
        except (ValidationError, json.JSONDecodeError):
            update_current_span(metadata={"failure": "invalid model output"})
            raise
        required = set() if isinstance(output, TriageOutput) else {"findings"}
        if isinstance(output, AggregatorOutput):
            required.add("summary")
        if not required <= output.model_fields_set:
            update_current_span(metadata={"failure": "missing required response fields"})
            raise ValueError(f"{name} omitted {sorted(required - output.model_fields_set)}")
        if isinstance(output, TriageOutput):
            update_current_span(
                output=output.model_dump_json(),
                expected_output=reference.model_dump_json(),
                metrics=[Routing()],
            )
        else:
            expected = (
                reference if isinstance(output, AggregatorOutput) else reference.for_agent(name)
            )
            update_current_span(
                output=json.dumps([finding.model_dump() for finding in output.findings]),
                expected_output=expected.model_dump_json(),
            )
            if target == "pipeline" and name != "aggregator":
                update_current_span(metrics=finding_metrics(judge, bool(output.findings)))
        return output, execution

    return run


@observe(name="review")
async def review(golden: Golden, target: str):
    change = ReviewInput.model_validate_json(golden.input)
    reference = Reference.model_validate_json(golden.expected_output)
    key = os.environ["TRIAGEN_EVAL_OPENAI_API_KEY"]
    settings = Settings(openai_api_key=key)
    if any(
        model == GENERATOR or model.startswith(f"{GENERATOR}-")
        for model in (settings.openai_fast_model, settings.openai_pro_model)
    ):
        pytest.fail("The judge must be independent of both agent models")
    judge = make_judge(key)
    pipeline = ReviewOrchestrator(settings)
    agents = {
        name: getattr(pipeline, f"{name}_agent") for name in ("triage", *SPECIALISTS, "aggregator")
    }
    metadata = {
        "case": golden.name,
        "target": target,
        "dataset_sha256": hashlib.sha256(SELECTED_DATASET.read_bytes()).hexdigest(),
        "commit": os.getenv("TRIAGEN_EVAL_COMMIT", "unknown"),
        "judge": JUDGE,
        "models": {name: agent.model_name for name, agent in agents.items()},
    }
    update_current_trace(name=f"{golden.name}/{target}", input=golden.input, metadata=metadata)

    with ExitStack() as stack:
        for agent in agents.values():
            traced = observed_run(agent, change, reference, judge, target)
            stack.enter_context(patch.object(agent, "run", traced))
        if target == "pipeline":
            result = await pipeline.run_pipeline(change.context, change.memory())
            output = result.aggregator_output
            completed = {t.agent_name for t in result.agent_telemetries}
            dispatched = result.routing["dispatched_agents"]
            metadata.update(
                recommended=result.routing["recommended_agents"],
                required=reference.required_agents,
                policy_required=result.routing["required_agents"],
                added=result.routing["added_agents"],
                fallback_reason=result.routing["fallback_reason"],
                dispatched=dispatched,
                skipped=sorted(set(SPECIALISTS) - set(dispatched)),
                failed=sorted(set(dispatched) - completed),
            )
        elif target == "aggregator":
            candidates = fixed_findings(reference)
            metadata["fixed_findings"] = {
                name: [finding.model_dump() for finding in items]
                for name, items in candidates.items()
            }
            output, _ = await agents[target].run(
                change.context,
                triage=TriageOutput(summary=change.context.description),
                agent_findings=candidates,
            )
        else:
            kwargs = {"memory_bundle": change.memory()} if target == "codebase_context" else {}
            output, _ = await agents[target].run(change.context, **kwargs)
            reference = reference.for_agent(target)
    findings = json.dumps([finding.model_dump() for finding in output.findings])
    update_current_span(input=golden.input, output=findings)
    update_current_trace(
        output=findings,
        expected_output=reference.model_dump_json(),
        metadata=metadata,
    )
    return finding_metrics(judge, bool(output.findings))


@pytest.mark.parametrize(("golden", "target"), cases())
def test_review(golden: Golden, target: str):
    if not get_is_running_deepeval() or is_confident():
        pytest.fail("Use the local DeepEval runner without Confident AI credentials")
    metrics = asyncio.run(review(golden, target))
    assert_test(golden=golden, metrics=metrics)
