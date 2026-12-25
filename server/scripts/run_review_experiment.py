"""Run the versioned synthetic PR review dataset in a nonproduction project."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from langfuse import Evaluation, Langfuse
from langfuse.api import DatasetItem
from pydantic import BaseModel

from server.config import Settings, get_settings
from server.domains.agents.orchestrator import ReviewOrchestrator
from server.domains.github.schemas import PRDiffContext
from server.domains.memory.schemas import MemoryContextBundle
from server.infrastructure.observability import use_client

DATASET = "triagen-pr-review-v1"
FIXTURES = Path(__file__).resolve().parents[1] / "evals" / "pr_review_v1.json"


class ReviewInput(BaseModel):
    pr_context: PRDiffContext
    memory_bundle: MemoryContextBundle | None = None


def evaluate_review(*, output: Any, expected_output: Any, **_kwargs: Any) -> list[Evaluation]:
    if output is None:
        return []
    findings = output["findings"]
    if expected_output.get("clean") is True:
        return [
            Evaluation(name="clean_pr_has_no_findings", value=not findings, data_type="BOOLEAN")
        ]
    anchors = expected_output["anchors"]
    if not anchors:
        return []
    matched = sum(
        any(
            finding["file_path"] == anchor["file_path"]
            and finding["start_line"] is not None
            and anchor["start_line"] <= finding["start_line"] <= anchor["end_line"]
            for finding in findings
        )
        for anchor in anchors
    )
    return [
        Evaluation(
            name="expected_finding_anchor_recall", value=matched / len(anchors), data_type="NUMERIC"
        )
    ]


def verify_dataset(items: Sequence[DatasetItem]) -> None:
    """Only send checked-in synthetic inputs and labels through the experiment."""
    fixtures = json.loads(FIXTURES.read_text(encoding="utf-8"))
    approved = {
        fixture["id"]: (fixture["input"], fixture["expected_output"]) for fixture in fixtures
    }
    hosted = {
        (item.metadata or {}).get("case"): (item.input, item.expected_output) for item in items
    }
    if len(items) != len(approved) or hosted != approved:
        raise ValueError(
            "The dataset version must match the checked-in synthetic inputs and labels."
        )


def run_experiment(
    client: Langfuse, settings: Settings, *, dataset_version: datetime, label: str, commit: str
) -> int:
    dataset = client.get_dataset(DATASET, version=dataset_version)
    verify_dataset(dataset.items)

    async def review_item(*, item: DatasetItem, **_kwargs: Any) -> dict[str, Any]:
        data = ReviewInput.model_validate(item.input)
        try:
            with use_client(client):
                result = await ReviewOrchestrator(settings).run_pipeline(
                    data.pr_context, memory_bundle=data.memory_bundle
                )
        except Exception as error:
            raise RuntimeError(f"Review pipeline failed ({type(error).__name__})") from None
        return {
            **result.aggregator_output.model_dump(mode="json"),
            "triage": result.triage.model_dump(mode="json"),
            "failed_specialists": result.failed_specialists,
        }

    run = dataset.run_experiment(
        name="Triagen PR review baseline",
        run_name=f"{label}-{commit[:12]}-{datetime.now(UTC):%Y%m%dT%H%M%S%fZ}",
        task=review_item,
        evaluators=[evaluate_review],
        max_concurrency=1,
        metadata={
            "dataset_version": dataset_version.isoformat(),
            "git_commit": commit,
            "fast_model": settings.openai_fast_model,
            "pro_model": settings.openai_pro_model,
        },
    )
    # Some Windows consoles cannot encode the SDK report's icons.
    encoding = sys.stdout.encoding or "utf-8"
    report = run.format().encode(encoding, errors="replace").decode(encoding)
    print(report)  # noqa: T201
    finished = len(run.item_results) == len(dataset.items) and all(
        item.output is not None and item.evaluations for item in run.item_results
    )
    return 0 if finished else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset-version", required=True, help="UTC dataset version in ISO 8601")
    parser.add_argument("--label", required=True, help="Comparison label, for example baseline")
    parser.add_argument("--commit", required=True, help="Git commit for the prompt and server code")
    args = parser.parse_args()
    try:
        version = datetime.fromisoformat(args.dataset_version)
        if version.tzinfo is None:
            raise ValueError
        version = version.astimezone(UTC)
    except ValueError:
        parser.error("--dataset-version must be an ISO 8601 timestamp with an offset")
    settings = get_settings()
    if settings.app_env not in {"development", "test", "staging"}:
        parser.error("Run experiments in a nonproduction environment with separate Langfuse keys.")
    if not all(
        (
            settings.langfuse_tracing_enabled,
            settings.langfuse_public_key,
            settings.langfuse_secret_key,
            settings.langfuse_base_url,
            settings.openai_api_key,
        )
    ):
        parser.error(
            "Set the OpenAI key and enable Langfuse with nonproduction project credentials."
        )

    client = Langfuse(
        public_key=settings.langfuse_public_key,
        secret_key=settings.langfuse_secret_key,
        base_url=settings.langfuse_base_url,
        environment="evaluation",
    )
    try:
        return run_experiment(
            client, settings, dataset_version=version, label=args.label, commit=args.commit
        )
    finally:
        client.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
