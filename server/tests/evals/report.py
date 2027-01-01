"""Summarize one local DeepEval run without mixing pipeline and standalone scores."""

import hashlib
import json
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path
from statistics import mean

from server.domains.agents.base import RawFinding

from .dataset import DATASET, Reference, ReviewInput, planned_cases
from .metrics import Judgments, exact_matches, summarize


def recover_scores(database: Path, run_id: int) -> dict[int, tuple[str, dict]]:
    """Recover rejected verdicts without changing DeepEval's recorded errors or scores."""
    path = database.with_name(f"baseline-{run_id}-reviews.json")
    reviewed = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    recovered = {}
    with closing(sqlite3.connect(database)) as db:
        rows = db.execute(
            """SELECT t.id, t.uuid, t.output_json, c.input, c.expected_output
               FROM traces t JOIN test_runs r ON t.test_run_id = r.id
               JOIN test_cases c ON t.test_case_id = c.id
               JOIN metric_data m ON m.owner_type = 'trace' AND m.owner_id = t.id
               WHERE (r.id = ? OR r.identifier = ?) AND m.name = 'Issue recall and finding quality'
               AND m.error IN ('ValueError: Expected exactly one verdict for each finding',
                              'ValueError: Only a supported finding can match a reference issue')
               AND NOT EXISTS (SELECT 1 FROM metric_data other
                   LEFT JOIN spans s ON other.owner_type = 'span' AND s.id = other.owner_id
                   WHERE other.error IS NOT NULL AND other.id != m.id AND
                   (s.trace_id = t.id OR
                   (other.owner_type = 'trace' AND other.owner_id = t.id)))""",
            (run_id, f"resume-{run_id}"),
        )
        for trace_id, uuid, output, source, expected in rows:
            reference = Reference.model_validate_json(expected)
            findings = [RawFinding.model_validate(f) for f in json.loads(json.loads(output))]
            verdicts = exact_matches(reference, findings)
            method = "exact reference match"
            if verdicts is None and uuid in reviewed:
                verdicts = Judgments.model_validate(reviewed[uuid])
                method = "manual review"
            if verdicts is not None:
                result = summarize(
                    ReviewInput.model_validate_json(source), reference, findings, verdicts
                )
                recovered[trace_id] = (method, result)
    return recovered


def coverage(database: Path, run_id: int, dataset: Path = DATASET) -> tuple[dict, list[str]]:
    """Match the frozen test plan to complete traces, including retries of this run."""
    expected = {f"{golden.name}/{target}" for golden, target in planned_cases(dataset)}
    digest = hashlib.sha256(dataset.read_bytes()).hexdigest()
    recovered = recover_scores(database, run_id)
    saved = {}
    with closing(sqlite3.connect(database)) as db:
        traces = db.execute(
            """SELECT t.name, t.id, t.metadata_json, t.status,
                      EXISTS (SELECT 1 FROM metric_data m
                              WHERE m.owner_type = 'trace' AND m.owner_id = t.id
                              AND m.name IN ('Issue recall and finding quality', 'Clean case')
                              AND m.score IS NOT NULL),
                      EXISTS (SELECT 1 FROM metric_data m
                              LEFT JOIN spans s ON m.owner_type = 'span' AND s.id = m.owner_id
                              WHERE m.error IS NOT NULL AND (s.trace_id = t.id OR
                                  (m.owner_type = 'trace' AND m.owner_id = t.id)))
               FROM traces t JOIN test_runs r ON r.id = t.test_run_id
               WHERE r.id = ? OR r.identifier = ? ORDER BY r.id, t.id""",
            (run_id, f"resume-{run_id}"),
        )
        for name, trace_id, raw, status, scored, errors in traces:
            meta = json.loads(raw)
            if meta["dataset_sha256"] != digest or name not in expected:
                raise ValueError("Saved results do not match the current dataset and test plan")
            if trace_id in recovered:
                meta["recovery"] = recovered[trace_id]
            if (
                ((scored and not errors) or trace_id in recovered)
                and not meta.get("failed")
                and status.lower() == "success"
            ):
                saved[name] = (trace_id, meta)
    return saved, sorted(expected - saved.keys())


def write_report(database: Path, run_id: int, dataset: Path = DATASET) -> Path:
    saved, missing = coverage(database, run_id, dataset)
    totals = defaultdict(Counter)
    actions = defaultdict(list)
    details = []
    with closing(sqlite3.connect(database)) as db:
        if not saved:
            raise ValueError("The run has no complete traces")
        runs = db.execute(
            """SELECT id, run_duration, evaluation_cost FROM test_runs
               WHERE id = ? OR identifier = ? ORDER BY id""",
            (run_id, f"resume-{run_id}"),
        ).fetchall()
        for trace_id, meta in saved.values():
            case, target = meta["case"], meta["target"]
            if target == "pipeline":
                if "required" in meta:
                    required = set(meta["required"])
                    dispatched = set(meta["dispatched"])
                    dispatch = totals["pipeline/dispatch"]
                    dispatch["cases"] += 1
                    dispatch["expected"] += len(required)
                    dispatch["matched"] += len(required & dispatched)
                    dispatch["extra"] += len(dispatched - required)
                    details.append(
                        f"- {case} recommended {meta['recommended']}, required {meta['required']}, "
                        f"policy minimum {meta['policy_required']}, added {meta['added']}, "
                        f"missing {sorted(required - dispatched)}, "
                        f"extra {sorted(dispatched - required)}."
                    )
                    for name in required | dispatched:
                        route = totals[f"dispatch/{name}"]
                        route["cases"] += 1
                        route["expected"] += int(name in required)
                        route["matched"] += int(name in required and name in dispatched)
                        route["extra"] += int(name in dispatched and name not in required)
                details.append(
                    f"- {case} dispatched {meta.get('dispatched', [])}, "
                    f"skipped {meta.get('skipped', [])}, failed {meta.get('failed', [])}."
                )
            metrics = db.execute(
                """
                SELECT ?, name, score, reason, error FROM metric_data
                WHERE owner_type = 'trace' AND owner_id = ?
                UNION ALL
                SELECT s.name, m.name, m.score, m.reason, m.error FROM spans s
                JOIN metric_data m ON m.owner_type = 'span' AND m.owner_id = s.id
                WHERE s.trace_id = ?
                """,
                (target, trace_id, trace_id),
            )
            for agent, name, score, reason, error in metrics:
                group = f"pipeline/{agent}" if target == "pipeline" else f"standalone/{agent}"
                if agent == "pipeline":
                    group = "final review"
                if (
                    error
                    and agent == target
                    and name == "Issue recall and finding quality"
                    and "recovery" in meta
                ):
                    method, result = meta["recovery"]
                    details.append(f"- {case} · {group} · {method} after judge error. {error}")
                    reason = json.dumps(result)
                elif error:
                    details.append(f"- {case} · {group} · {name} error: {error}")
                    continue
                if name.startswith("Actionability"):
                    if score is not None:
                        actions[group].append(score)
                    continue
                if name not in ("Triage routing", "Issue recall and finding quality", "Clean case"):
                    continue
                result = json.loads(reason)
                counts = totals[group]
                counts["cases"] += 1
                if name == "Triage routing":
                    counts["expected"] += len(result["required"])
                    counts["matched"] += len(result["required"]) - len(result["missed"])
                    counts["extra"] += len(result["extra"])
                    if result["missed"] or result["extra"]:
                        details.append(
                            f"- {case} · Triage missed {result['missed']}, extra {result['extra']}."
                        )
                    continue
                counts.update({key: result[key] for key in ("matched", "expected", "findings")})
                if group == "final review":
                    details.append(
                        f"- {case} matched {result['matched']}/{result['expected']} issues "
                        f"and reported {len(result['unsupported'])}/{result['findings']} "
                        "unsupported findings."
                    )
                if not result["expected"]:
                    counts["clean"] += 1
                    counts["clean_flagged"] += int(bool(result["findings"]))
                for key in (
                    "unsupported",
                    "uncertain",
                    "duplicates",
                    "additional_supported",
                    "severity_errors",
                ):
                    counts[key] += len(result[key])
                counts["invalid"] += result["locations"].count("invalid")
                counts["unverifiable"] += result["locations"].count("unverifiable")
                counts["priority_errors"] += int(result["priority_order_correct"] is False)
                flags = {
                    k: result[k]
                    for k in (
                        "missed",
                        "unsupported",
                        "uncertain",
                        "duplicates",
                        "additional_supported",
                        "severity_errors",
                    )
                    if result[k]
                }
                if (
                    flags
                    or result["priority_order_correct"] is False
                    or any(loc in ("invalid", "unverifiable") for loc in result["locations"])
                ):
                    details.append(
                        f"- {case} · {group} · {flags} · locations {result['locations']} "
                        f"· priority order {result['priority_order_correct']}"
                    )
        failures = db.execute(
            """SELECT t.name, s.name, s.status FROM spans s JOIN traces t ON t.id = s.trace_id
               JOIN test_runs r ON r.id = t.test_run_id
               WHERE (r.id = ? OR r.identifier = ?) AND s.error IS NOT NULL""",
            (run_id, f"resume-{run_id}"),
        )
        for case, agent, status in failures:
            details.append(f"- {case} · {agent} · {status}")

    methods = Counter(entry["recovery"][0] for _, entry in saved.values() if "recovery" in entry)
    lines = [
        f"# Review baseline {run_id}",
        "",
        f"Dataset {dataset.name}",
        "",
        *[
            f"Run {identifier} · {duration or 0:.1f} seconds · "
            + (f"DeepEval cost ${cost:.4f}" if cost is not None else "cost unavailable")
            for identifier, duration, cost in runs
        ],
        "",
        f"**Coverage {len(saved)}/{len(saved) + len(missing)} tests**",
        "",
        *(
            [
                f"Recovered from saved outputs: {methods['exact reference match']} exact reference "
                f"matches and {methods['manual review']} manual reviews. The original DeepEval "
                "errors remain in SQLite. The totals below include the recovered scores.",
                "",
            ]
            if methods
            else []
        ),
        *(
            [f"Incomplete tests ({len(missing)})", "", *[f"- {name}" for name in missing], ""]
            if missing
            else []
        ),
        f"Dataset SHA-256 {meta['dataset_sha256']} · commit {meta['commit']} "
        f"· judge {meta['judge']}",
        "",
        "Agent models " + ", ".join(f"{k} = {v}" for k, v in meta["models"].items()),
        "",
        "Counts cover completed measurements. A zero denominator means the metric is inapplicable.",
        "",
        "| Target | Cases | Matched / expected | Unsupported / findings | Flagged / clean | "
        "Duplicates | Invalid / unverifiable | Severity / priority errors | Actionability (n) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for group, c in sorted(totals.items()):
        matches = f"{c['matched']}/{c['expected']}"
        if group in ("pipeline/triage", "pipeline/dispatch") or group.startswith("dispatch/"):
            lines.append(f"| {group} | {c['cases']} | {matches} | — | — | — | — | — | — |")
            details.append(f"- {group} had {c['extra']} extra routes across the run.")
            continue
        action = f"{mean(actions[group]):.2f} ({len(actions[group])})" if actions[group] else "—"
        lines.append(
            f"| {group} | {c['cases']} | {matches} | {c['unsupported']}/{c['findings']} | "
            f"{c['clean_flagged']}/{c['clean']} | {c['duplicates']} | "
            f"{c['invalid']}/{c['unverifiable']} | {c['severity_errors']}/{c['priority_errors']} | "
            f"{action} |"
        )
    lines.extend(["", "## Case details", "", *details])
    path = database.with_name(f"baseline-{run_id}.md")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path
