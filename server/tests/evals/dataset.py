"""Prepare synthetic PR sources, inspect DeepEval candidates and freeze reviewed labels."""

import argparse
import json
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from deepeval.dataset import EvaluationDataset
from pydantic import BaseModel, ConfigDict, Field, model_validator

from server.domains.github.diff import range_on_right_side, right_side_lines
from server.domains.github.schemas import GitHubFileChange, PRDiffContext
from server.domains.memory.schemas import MemoryContextBundle, RepoMemoryResponse

from .snapshots import Snapshot, snapshots

HERE = Path(__file__).resolve().parent
GENERATED = HERE / "generated"
HOLDOUT = HERE / "holdout.json"
DATASET = HERE / ".dataset.json"
PROMPTS = HERE.parents[1] / "src/server/domains/agents/prompts"
Specialist = Literal["security", "style", "test_coverage", "codebase_context"]
SPECIALISTS = ("security", "style", "test_coverage", "codebase_context")


class ReviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    context: PRDiffContext
    rule: str = ""

    def memory(self) -> MemoryContextBundle | None:
        if not self.rule:
            return None
        timestamp = datetime(2025, 1, 1, tzinfo=UTC)
        return MemoryContextBundle(
            repo_memories=[
                RepoMemoryResponse(
                    id="rule",
                    repository_id="synthetic",
                    memory_type="convention",
                    key="Service rule",
                    value=self.rule,
                    relevance_score=1,
                    created_at=timestamp,
                    updated_at=timestamp,
                )
            ]
        )


class Issue(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    agent: Specialist
    title: str = Field(min_length=1)
    evidence: str = Field(min_length=1)
    severity: Literal["critical", "warning", "suggestion", "info"]
    file_path: str | None
    start_line: int | None = Field(ge=1)
    end_line: int | None = Field(ge=1)


class Reference(BaseModel):
    model_config = ConfigDict(extra="forbid")

    required_agents: list[Specialist]
    issues: list[Issue]

    @model_validator(mode="after")
    def validate_routes(self):
        if len(set(self.required_agents)) != len(self.required_agents):
            raise ValueError("Duplicate required agent")
        if any(issue.agent not in self.required_agents for issue in self.issues):
            raise ValueError("Every issue must have a required specialist")
        return self

    def for_agent(self, name: str) -> "Reference":
        return self.model_copy(update={"issues": [i for i in self.issues if i.agent == name]})


def build_input(snapshot: Snapshot, number: int) -> ReviewInput:
    files = []
    for path, source in snapshot.files.items():
        lines = source.splitlines()
        patch = f"@@ -0,0 +1,{len(lines)} @@\n" + "\n".join("+" + line for line in lines)
        if snapshot.incomplete:
            patch = "@@ -5,2 +5,2 @@\n-    return None\n+" + source
        files.append(
            GitHubFileChange(
                filename=path,
                status="modified" if snapshot.incomplete else "added",
                additions=len(lines),
                deletions=int(snapshot.incomplete),
                changes=len(lines) + int(snapshot.incomplete),
                patch=patch,
            )
        )
    raw_diff = "\n".join(f"--- a/{f.filename}\n+++ b/{f.filename}\n{f.patch}" for f in files)
    return ReviewInput(
        context=PRDiffContext(
            repo_full_name="synthetic/review",
            pr_number=number,
            title="Update " + ", ".join(f.filename for f in files),
            description=snapshot.description,
            author="fixture",
            base_branch="main",
            head_branch="change",
            head_sha=f"{number:040x}",
            additions=sum(f.additions for f in files),
            deletions=sum(f.deletions for f in files),
            changed_files_count=len(files),
            files=files,
            raw_diff=raw_diff,
        ),
        rule=snapshot.rule,
    )


def sources() -> dict[str, ReviewInput]:
    return {s.name: build_input(s, number) for number, s in enumerate(snapshots(), 1)}


def prepare() -> None:
    """Provide one source context per PR. The generated labels need human review."""
    guidelines = []
    for name in ("triage", *SPECIALISTS, "aggregator"):
        prompt = (PROMPTS / f"{name}.md").read_text(encoding="utf-8")
        guidelines.append(prompt.split("Return a JSON", 1)[0].split("Respond ONLY", 1)[0])
    contexts = [[name, change.model_dump_json(), *guidelines] for name, change in sources().items()]
    GENERATED.mkdir(exist_ok=True)
    (GENERATED / "contexts.json").write_text(json.dumps(contexts, indent=2), encoding="utf-8")
    sys.stdout.write(f"Prepared {len(contexts)} PR contexts in {GENERATED / 'contexts.json'}\n")


def load_goldens(path: Path) -> EvaluationDataset:
    dataset = EvaluationDataset()
    dataset.add_goldens_from_json_file(file_path=str(path))
    return dataset


def planned_cases(path: Path = DATASET):
    """Use the same case IDs for collection, result checks and targeted retries."""
    goldens = load_goldens(path).goldens
    references = {}
    for golden in goldens:
        if not golden.name or golden.name in references:
            raise ValueError("Each case needs a unique name")
        change = ReviewInput.model_validate_json(golden.input)
        reference = Reference.model_validate_json(golden.expected_output)
        validate(golden.name, change, reference)
        references[golden.name] = reference
        yield golden, "pipeline"

    for agent in SPECIALISTS:
        positive = next(g for g in goldens if references[g.name].for_agent(agent).issues)
        clean = next(
            g
            for g in goldens
            if agent in references[g.name].required_agents
            and not references[g.name].for_agent(agent).issues
        )
        for golden in (positive, clean):
            yield golden, agent
    for golden in goldens:
        if golden.name.startswith("combined-") or not references[golden.name].issues:
            yield golden, "aggregator"


def review() -> None:
    """Bind the generated labels to their exact source diffs, even after input rewriting."""
    candidates = load_goldens(GENERATED / "candidates.json")
    inputs = sources()
    records = {}
    for golden in candidates.goldens:
        name = golden.context[0]
        if name in records or golden.context[1] != inputs[name].model_dump_json():
            raise ValueError(f"Duplicate or stale source: {name}")
        text = (golden.expected_output or "").strip()
        if text.startswith("```"):
            text = text.partition("\n")[2].rsplit("```", 1)[0]
        try:
            labels = json.loads(text)
        except json.JSONDecodeError:
            # Preserve malformed candidates for review instead of losing the whole batch.
            labels = text
            sys.stderr.write(f"{name}: replace the generated text with a JSON reference.\n")
        records[name] = {
            "name": name,
            "input": inputs[name].model_dump(mode="json"),
            "expected_output": labels,
        }
    if records.keys() != inputs.keys():
        raise ValueError(f"Missing candidates: {sorted(inputs.keys() - records.keys())}")
    path = GENERATED / "review.json"
    with path.open("x", encoding="utf-8") as file:
        json.dump([records[name] for name in inputs], file, indent=2, ensure_ascii=False)
    sys.stdout.write(f"Review the labels in {path} before freezing the dataset.\n")


def validate(name: str, change: ReviewInput, reference: Reference) -> None:
    files = {file.filename: file for file in change.context.files}
    for issue in reference.issues:
        if issue.file_path is None:
            if issue.start_line is not None or issue.end_line is not None:
                raise ValueError(f"{name}: inline range requires a file path for {issue.title}")
            continue
        if issue.file_path not in files:
            raise ValueError(f"{name}: unknown path {issue.file_path}")
        if issue.start_line is None and issue.end_line is None:
            continue
        lines, _ = right_side_lines(files[issue.file_path])
        if issue.start_line is None or not range_on_right_side(
            lines, issue.start_line, issue.end_line or issue.start_line
        ):
            raise ValueError(f"{name}: invalid inline range for {issue.title}")


def freeze() -> None:
    rows = json.loads((GENERATED / "review.json").read_text(encoding="utf-8"))
    inputs = sources()
    if Counter(row["name"] for row in rows) != Counter(inputs.keys()):
        raise ValueError("Expected one reviewed record for every PR")
    result = []
    counts = Counter()
    for row in rows:
        name = row["name"]
        change = ReviewInput.model_validate(row["input"])
        if change != inputs[name]:
            raise ValueError(f"{name}: source differs from the original PR")
        try:
            reference = Reference.model_validate(row["expected_output"])
        except ValueError as error:
            raise ValueError(f"{name}: invalid reference in review.json: {error}") from error
        validate(name, change, reference)
        counts.update(issue.agent for issue in reference.issues)
        result.append(
            {
                "name": name,
                "input": change.model_dump_json(),
                "expected_output": reference.model_dump_json(),
            }
        )
    clean_routes = set()
    for row in rows:
        ref = row["expected_output"]
        clean_routes.update(set(ref["required_agents"]) - {i["agent"] for i in ref["issues"]})
    if set(counts) != set(SPECIALISTS) or clean_routes != set(SPECIALISTS):
        raise ValueError("Include a positive and a no-finding example for each specialist")
    if all(row["expected_output"]["issues"] for row in rows):
        raise ValueError("Include at least one clean final review")
    with DATASET.open("x", encoding="utf-8") as file:
        json.dump(result, file, indent=2, ensure_ascii=False)
    sys.stdout.write(
        f"Saved {len(result)} cases to {DATASET}. Issues by specialist: {dict(counts)}\n"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("step", choices=("prepare", "review", "freeze"))
    steps = {"prepare": prepare, "review": review, "freeze": freeze}
    steps[parser.parse_args().step]()
