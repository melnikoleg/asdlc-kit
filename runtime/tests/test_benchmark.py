import json

import pytest

from runtime.benchmark import ARMS, report
from runtime.claude_runner import Usage
from runtime.metrics import build_metric, write_metrics


def test_paired_benchmark_accounts_for_compilation_and_incomplete_runs(tmp_path):
    entries = []
    for task in range(8):
        for arm in ARMS:
            docs = tmp_path / f"{task}-{arm}"
            docs.mkdir()
            entries.append({"task": task, "repeat": 1, "arm": arm, "setup": "fixed",
                            "docs": docs.name, "elapsed_ms": 100})
            state = {"phase": "done" if task != 0 or arm != "warm" else "implement",
                     "skill_cache_full": arm != "off",
                     "skill_cache_status": "hit" if arm == "warm" else "cold"}
            (docs / "STATE.json").write_text(json.dumps(state), encoding="utf-8")
            usage = Usage(input_tokens=60 if arm == "cold" else 40, cache_read_tokens=20,
                          provider="codex", attempts=1, unpriced_calls=1,
                          compiler_calls=int(arm == "cold"), capsule_offered=arm == "warm")
            write_metrics([build_metric("developer", "APPROVED", usage, 0)], docs)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"trials": entries}), encoding="utf-8")
    measured = report(manifest)
    assert measured["off"]["uncached_input_tokens_per_pass"] == 20
    assert measured["cold"]["uncached_input_tokens_per_pass"] == 40
    assert measured["cold"]["compiler_calls"] == 8
    assert measured["warm"]["incomplete"] == 1
    assert measured["warm"]["pass_rate"] == 7 / 8
    assert measured["warm"]["uncached_input_tokens_per_pass"] is None
    assert measured["warm"]["codebase_replays"] == 8
    assert measured["warm"]["reported_cost_usd"] is None
    entries[-1]["setup"] = "different"
    manifest.write_text(json.dumps({"trials": entries}), encoding="utf-8")
    with pytest.raises(ValueError, match="Different base/model/limits"):
        report(manifest)


def test_freehand_report_uses_pairing_and_requires_measured_efficiency(tmp_path):
    from runtime.benchmark import freehand_report

    entries = []
    manifest = tmp_path / "manifest.json"
    passes = {"A": 1, "B": 4, "C": 7, "D": 6, "E": 8}
    for repeat in (1, 2):
        for arm, count in passes.items():
            for task in range(8):
                docs = tmp_path / f"{arm}{repeat}-{task}"
                docs.mkdir()
                entries.append({"task": task, "repeat": repeat, "arm": arm, "setup": "fixed",
                                "inputs": {"PLAN.md": str(task)}, "docs": docs.name, "elapsed_ms": 100,
                                "planning_metrics": 1, "usage_complete": True})
                (docs / "STATE.json").write_text(json.dumps({"phase": "done" if task < count else "escalated"}))
                planning = build_metric("planner", "APPROVED", Usage(input_tokens=10_000), 0)
                tokens = 85 if arm == "E" else 87 if arm == "C" else 100
                execution = build_metric("developer", "APPROVED", Usage(input_tokens=tokens), 1)
                write_metrics([planning, execution], docs)
    # Adjust C to exactly 100 tokens per success.
    for entry in entries:
        if entry["arm"] == "C":
            docs = tmp_path / entry["docs"]
            tokens = 88 if entry["task"] < 4 else 87
            write_metrics([planning, build_metric("developer", "APPROVED", Usage(input_tokens=tokens), 1)], docs)

    def report_entries():
        manifest.write_text(json.dumps({"tasks": list(range(8)), "trials": entries}))
        return freehand_report(manifest)

    result = report_entries()
    assert result["groups"]["E1"]["tokens_per_pass"] == 85
    assert result["comparisons"]["E"]["confirmed"]
    entries[-1]["usage_complete"] = False
    assert not report_entries()["comparisons"]["E"]["confirmed"]
    entries[-1]["inputs"] = {"PLAN.md": "different"}
    with pytest.raises(ValueError, match="Mismatched"):
        report_entries()


def test_freehand_patch_isolation(tmp_path):
    import os
    from pathlib import Path
    import runpy
    import subprocess
    import sys

    helper = runpy.run_path(str(Path(__file__).resolve().parents[2] / "docs/freehand/run.py"))
    prompts = {}
    snippet = """
import json
from pathlib import Path
from types import SimpleNamespace
from runtime.nodes.developer import _fix_prompt, _normal_prompt
docs = Path.cwd()
for name in ('QA.md', 'REVIEW.md'):
    (docs / name).touch()
config = SimpleNamespace(docs_for=lambda _: docs)
failure = {'public': {'command': 'check', 'output': 'AssertionError: current blocker'}}
print(json.dumps([
    _normal_prompt('example'),
    _fix_prompt('example', ['qa'], {}, config),
    _fix_prompt('example', ['developer'], failure, config),
]))
"""
    for arm in "ABCDE":
        variant = helper["runtime_variant"](tmp_path, arm)
        prompts[arm] = json.loads(subprocess.check_output(
            [sys.executable, "-c", snippet], cwd=variant,
            env=os.environ | {"PYTHONPATH": str(variant)}, text=True,
        ))
    assert prompts["A"][0] == prompts["B"][0] == prompts["D"][0]
    assert prompts["C"][0] == prompts["E"][0] != prompts["B"][0]
    assert prompts["B"][1:] == prompts["C"][1:]
    assert prompts["D"][1:] == prompts["E"][1:] != prompts["B"][1:]
    for group in "BCDE":
        _, qa, public = prompts[group]
        assert "QA.md" in qa and "REVIEW.md" not in qa
        assert "current blocker" in public and "REVIEW.md" not in public and "QA.md" not in public
