"""Summarize paired ASDLC runs using only public runtime reports."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path
from statistics import median

from .metrics import load_metrics, summarize

ARMS = ("off", "cold", "warm")


def report(manifest: Path) -> dict:
    entries = json.loads(manifest.read_text(encoding="utf-8"))["trials"]
    pairs = {}
    seen = set()
    for entry in entries:
        arm = entry["arm"]
        if arm not in ARMS:
            raise ValueError(f"Unknown arm: {arm}")
        key = (entry["task"], entry["repeat"])
        paired = pairs.setdefault(key, {})
        directory = (manifest.parent / entry["docs"]).resolve()
        if arm in paired or directory in seen:
            raise ValueError(f"Duplicate arm or report directory for {key}")
        seen.add(directory)
        if type(entry["elapsed_ms"]) is not int or entry["elapsed_ms"] < 0:
            raise ValueError(f"Invalid active duration for {key}")
        paired[arm] = (entry, directory)

    if not pairs:
        raise ValueError("No trials")
    for key, paired in pairs.items():
        if set(paired) != set(ARMS):
            raise ValueError(f"Missing arm for {key}")
        if len({entry["setup"] for entry, _ in paired.values()}) != 1:
            raise ValueError(f"Different base/model/limits in pair {key}")

    result = {}
    for arm in ARMS:
        passed = incomplete = codebase_replays = capsules_offered = 0
        usage_complete = True
        durations = []
        all_metrics = {}
        compiler_outcomes: Counter[str] = Counter()
        for paired in pairs.values():
            entry, directory = paired[arm]
            state_path = directory / "STATE.json"
            state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.is_file() else {}
            phase = state.get("phase")
            if state.get("skill_cache_full") is not None and state["skill_cache_full"] != (arm != "off"):
                raise ValueError(f"Unexpected SkillCache setting for {directory}")
            passed += phase == "done"
            incomplete += phase not in {"done", "escalated"}
            codebase_replays += state.get("skill_cache_status") == "hit"
            durations.append(entry["elapsed_ms"])
            records = load_metrics(directory)
            usage_complete = usage_complete and bool(records and all(
                record.get("usage_version") == 2 and not record.get("unmeasured_calls")
                for record in records
            ))
            capsules_offered += sum(bool(record.get("capsule_offered")) for record in records)
            compiler_outcomes.update(
                record["compiler_outcome"] for record in records if record.get("compiler_outcome")
            )
            all_metrics[str(directory)] = records
        totals = summarize(all_metrics)["totals"]
        result[arm] = {
            "trials": len(pairs),
            "passed_held_out": passed,
            "pass_rate": passed / len(pairs),
            "incomplete": incomplete,
            "median_active_ms": median(durations),
            "observed_uncached_input_tokens": totals["uncached_input_tokens"],
            "observed_cache_read_rate": (
                totals["cache_read_tokens"] / totals["input_tokens"] if totals["input_tokens"] else None
            ),
            "uncached_input_tokens_per_pass": (
                totals["uncached_input_tokens"] / passed if passed and usage_complete and not incomplete else None
            ),
            "reported_cost_usd": totals["cost_usd"],
            "unpriced_calls": totals["unpriced_calls"],
            "unmeasured_calls": totals["unmeasured_calls"],
            "compiler_calls": totals["compiler_calls"],
            "compiler_outcomes": dict(compiler_outcomes),
            "capsules_offered": capsules_offered,
            "codebase_replays": codebase_replays,
            "complete_usage_reports": usage_complete and not incomplete,
        }
    return result


def freehand_report(manifest: Path) -> dict:
    data = json.loads(manifest.read_text(encoding="utf-8"))
    tasks = set(data["tasks"])
    if len(tasks) != 8 or len(data["tasks"]) != 8:
        raise ValueError("Expected eight distinct tasks")
    groups = {}
    inputs = {}
    paths = set()
    for entry in data["trials"]:
        group, round_number, task = entry["arm"], entry["repeat"], entry["task"]
        rows = groups.setdefault((group, round_number), {})
        docs = (manifest.parent / entry["docs"]).resolve()
        if group not in "ABCDE" or len(group) != 1 or round_number not in {1, 2} or task not in tasks:
            raise ValueError("Unknown group, round or task")
        if task in rows or docs in paths:
            raise ValueError("Duplicate trial")
        paths.add(docs)
        key = (entry["setup"], entry["inputs"])
        if inputs.setdefault(task, key) != key:
            raise ValueError(f"Mismatched setup or approved inputs for {task}")
        if entry["elapsed_ms"] < 0 or entry["planning_metrics"] < 0:
            raise ValueError("Negative trial duration or planning record count")
        state_file = docs / "STATE.json"
        state = json.loads(state_file.read_text()) if state_file.is_file() else {}
        records = load_metrics(docs)[entry["planning_metrics"]:]
        phase = state.get("phase")
        rows[task] = {
            "phase": phase,
            "elapsed_ms": entry["elapsed_ms"],
            "fix_rounds": sum(r.get("node") == "developer" and r.get("iteration", 0) > 0 for r in records),
            "uncached_tokens": sum(r.get("uncached_input_tokens", 0) for r in records),
            "usage_complete": bool(records) and entry["usage_complete"] and all(
                r.get("usage_version") == 2 and not r.get("unmeasured_calls") for r in records
            ),
        }
    if any((group, 1) not in groups for group in "ABCD") or any(set(rows) != tasks for rows in groups.values()):
        raise ValueError("Missing trials")
    results = {}
    for (group, round_number), rows in groups.items():
        values = list(rows.values())
        passes = sum(row["phase"] == "done" for row in values)
        tokens = sum(row["uncached_tokens"] for row in values)
        complete = all(row["phase"] in {"done", "escalated"} for row in values)
        results[group, round_number] = {
            "tasks": rows,
            "passes": passes,
            "complete": complete,
            "fix_entries": sum(row["fix_rounds"] > 0 for row in values),
            "fix_recoveries": sum(row["fix_rounds"] > 0 and row["phase"] == "done" for row in values),
            "median_active_ms": median(row["elapsed_ms"] for row in values),
            "uncached_input_tokens": tokens,
            "tokens_per_pass": tokens / passes if passes and complete and all(
                row["usage_complete"] for row in values
            ) else None,
        }

    def compare(group, control, round_number):
        candidate = results.get((group, round_number))
        baseline = results.get((control, round_number))
        if not candidate or not baseline or not candidate["complete"] or not baseline["complete"]:
            return None
        outcomes = {}
        for task in sorted(tasks):
            diff = (candidate["tasks"][task]["phase"] == "done") - (baseline["tasks"][task]["phase"] == "done")
            outcomes[task] = ("loss", "tie", "win")[diff + 1]
        wins = list(outcomes.values()).count("win")
        losses = list(outcomes.values()).count("loss")
        before, after = baseline["tokens_per_pass"], candidate["tokens_per_pass"]
        efficient = (
            candidate["passes"] == 8 and before is not None and after is not None and before > 0
            and 100 * candidate["uncached_input_tokens"] * baseline["passes"]
            <= 85 * baseline["uncached_input_tokens"] * candidate["passes"]
        )
        return {"outcomes": outcomes, "wins": wins, "losses": losses, "qualifies": wins >= 2 and losses == 0,
                "efficiency": efficient, "control_passes": baseline["passes"]}

    comparisons = {}
    candidates = {"B": "A", "C": "B", "D": "B"}
    for group, control in {**candidates, "C_vs_A": "A", "D_vs_A": "A"}.items():
        rounds = [compare(group.split("_")[0], control, number) for number in (1, 2)]
        comparisons[group] = {"control": control, "rounds": rounds,
                              "confirmed": all(r and r["qualifies"] for r in rounds)}
    if comparisons["C"]["confirmed"] and comparisons["D"]["confirmed"]:
        def rank(group):
            rounds = [results[group, number] for number in (1, 2)]
            total_passes = sum(row["passes"] for row in rounds)
            tokens = sum(row["uncached_input_tokens"] for row in rounds) if all(
                row["tokens_per_pass"] is not None for row in rounds
            ) else float("inf")
            active = median(task["elapsed_ms"] for row in rounds for task in row["tasks"].values())
            return -total_passes, tokens / total_passes, active

        control = min(("C", "D"), key=rank)
        rounds = [compare("E", control, number) for number in (1, 2)]
        ceiling = any(results[control, number]["passes"] >= 7 for number in (1, 2))
        criterion = "efficiency" if ceiling else "qualifies"
        comparisons["E"] = {"control": control, "rounds": rounds, "criterion": criterion,
                            "confirmed": all(r and r[criterion] for r in rounds)}
    return {"groups": {f"{group}{number}": row for (group, number), row in results.items()},
            "comparisons": comparisons}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--freehand", action="store_true")
    args = parser.parse_args()
    try:
        result = freehand_report(args.manifest) if args.freehand else report(args.manifest)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
