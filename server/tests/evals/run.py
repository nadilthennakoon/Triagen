"""Run one explicit DeepEval operation with local storage and test-only credentials."""

import argparse
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing

from dotenv import dotenv_values

from .dataset import DATASET, GENERATED, HERE, HOLDOUT, prepare, review
from .metrics import GENERATOR
from .report import coverage, write_report

RESULTS = HERE / "results"
DATABASE = RESULTS / "deepeval.db"


def latest_run() -> int:
    if not DATABASE.exists():
        return 0
    with closing(sqlite3.connect(DATABASE)) as db:
        return db.execute("SELECT COALESCE(MAX(id), 0) FROM test_runs").fetchone()[0]


def generate(cli: str, env: dict[str, str]) -> int:
    for name in ("candidates.json", "review.json"):
        if (GENERATED / name).exists():
            raise SystemExit(f"Preserve or move the existing {name} before generating again.")
    prepare()
    command = [
        cli,
        "generate",
        "--method",
        "contexts",
        "--variation",
        "single-turn",
        "--contexts-file",
        str(GENERATED / "contexts.json"),
        "--max-goldens-per-context",
        "1",
        "--max-concurrent",
        "3",
        "--model",
        GENERATOR,
        "--output-dir",
        str(GENERATED),
        "--file-name",
        "candidates",
        "--scenario",
        "A developer asks Triagen to review a synthetic pull request.",
        "--task",
        "Review only the given PR and its stated requirements. Use the agent "
        "guidelines for routing. Do not invent unseen code or flag hypothetical problems.",
        "--input-format",
        "A request to review the supplied PR, preserving the case ID.",
        "--expected-output-format",
        "Return only a JSON object with required_agents (an array "
        "of security, style, test_coverage or codebase_context names) and issues (an array). "
        "Include required routes even on clean cases. Include codebase_context for a team rule. "
        "For each issue include agent, title, evidence, severity (critical, warning, suggestion "
        "or info), file_path, start_line and end_line. For summary-only issues use null "
        "for both line numbers and null for file_path if the issue spans multiple files. "
        "For inline issues use a changed file path and new-file line numbers. "
        "Use an empty issues array when the change is correct or evidence is insufficient.",
    ]
    completed = subprocess.run(command, env=env, check=False)  # noqa: S603 - fixed CLI
    if completed.returncode == 0:
        review()
    return completed.returncode


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("generate", "baseline", "holdout", "resume"))
    parser.add_argument("--holdout", action="store_true", help="Resume a holdout run")
    parser.add_argument("run_id", type=int, nargs="?")
    args = parser.parse_args()
    operation = args.operation
    if (operation == "resume") != (args.run_id is not None):
        parser.error("Specify the original run ID only with resume")
    if args.holdout and operation != "resume":
        parser.error("--holdout is for resume only")
    dataset = HOLDOUT if operation == "holdout" or args.holdout else DATASET
    if operation != "generate" and not dataset.exists():
        raise SystemExit(f"Missing reviewed dataset: {dataset}")
    if (
        operation != "generate"
        and sys.platform == "win32"
        and not importlib.util.find_spec("win32file")
    ):
        raise SystemExit(
            "Windows requires pywin32 for local run storage. Run uv sync --locked --group evals."
        )
    key = os.getenv("OPENAI_API_KEY") or dotenv_values(".env").get("OPENAI_API_KEY")
    if not key:
        raise SystemExit("Set OPENAI_API_KEY in the environment or server/.env.")
    git = shutil.which("git")
    cli = shutil.which("deepeval")
    if not cli:
        raise SystemExit("Install the evals dependency group first.")
    commit = "unknown"
    if git:
        commit = subprocess.run(  # noqa: S603 - fixed git arguments, no shell
            [git, "rev-parse", "HEAD"], capture_output=True, text=True, check=False
        ).stdout.strip()
    env = {
        **os.environ,
        "OPENAI_API_KEY": key,
        "TRIAGEN_EVAL_COMMIT": commit or "unknown",
        "DEEPEVAL_LOCAL_STORE": "sqlite",
        "DEEPEVAL_RESULTS_FOLDER": str(RESULTS),
        "DEEPEVAL_EVAL_MODE": "llm",
        "DEEPEVAL_TELEMETRY_OPT_OUT": "YES",
        "CONFIDENT_API_KEY": "",
        "PYTHONUTF8": "1",
    }
    if operation == "generate":
        return generate(cli, env)
    env.update(TRIAGEN_RUN_EVALS="1", TRIAGEN_EVAL_OPENAI_API_KEY=key)
    if dataset == HOLDOUT:
        env["TRIAGEN_EVAL_HOLDOUT"] = "1"
    else:
        env.pop("TRIAGEN_EVAL_HOLDOUT", None)
    env.pop("TRIAGEN_EVAL_SELECTION", None)
    before = latest_run()
    command = [cli, "test", "run", "tests/evals/test_review.py", "--ignore-errors", "--tb=short"]
    if operation == "resume":
        if not DATABASE.exists():
            raise SystemExit("No local results database found.")
        saved, missing = coverage(DATABASE, args.run_id, dataset)
        if not saved:
            raise SystemExit("No completed cases for this run ID.")
        if not missing:
            sys.stdout.write("All planned tests are already recorded.\n")
            return 0
        if any(meta["commit"] != env["TRIAGEN_EVAL_COMMIT"] for _, meta in saved.values()):
            raise SystemExit("The checked-out commit differs from the original run.")
        env["TRIAGEN_EVAL_SELECTION"] = json.dumps(missing)
        command.extend(["--identifier", f"resume-{args.run_id}"])
        sys.stdout.write(f"Retrying only {len(missing)} incomplete tests.\n")
    completed = subprocess.run(  # noqa: S603 - fixed DeepEval arguments, no shell
        command, env=env, check=False
    )
    run_id = latest_run()
    if run_id <= before:
        raise SystemExit("No new local run was saved. Check the DeepEval output above.")
    run_id = args.run_id or run_id
    path = write_report(DATABASE, run_id, dataset)
    sys.stdout.write(f"Baseline summary: {path}\n")
    saved, missing = coverage(DATABASE, run_id, dataset)
    if missing:
        sys.stderr.write(
            f"Incomplete evaluation: {len(saved)}/{len(saved) + len(missing)} tests saved. "
            f"See the report for missing IDs. Resume run {run_id}"
            f"{' with --holdout' if dataset == HOLDOUT else ''} to retry them.\n"
        )
        return 1
    return completed.returncode


if __name__ == "__main__":
    raise SystemExit(main())
