"""Run matched FreeHand trials with the normal ASDLC approval interrupt."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from runtime.metrics import load_metrics

KIT = Path(__file__).resolve().parents[2]
MODEL = "gpt-5.6-luna"
ENV = {key: value for key, value in os.environ.items() if not key.startswith("ASDLC_")}


def write_json(path, data):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, indent=2) + "\n")
    temporary.replace(path)


def invoke(workspace, runtime, task, arguments, log):
    env = ENV | {
        "ASDLC_REPO_ROOT": str(workspace), "ASDLC_PROVIDER": "codex",
        "ASDLC_CODEX_MODEL": MODEL, "ASDLC_CODE_MODE": "0", "ASDLC_MAX_ITERATIONS": "2",
        "CHECKPOINT_BACKEND": "sqlite", "PYTHONPATH": str(runtime), "PYTHONDONTWRITEBYTECODE": "1",
        "PATH": f"{Path(sys.executable).parent}:{ENV['PATH']}",
    }
    start = time.monotonic()
    with log.open("a") as output:
        child = subprocess.Popen(
            [sys.executable, "-m", "runtime.cli", task, *arguments],
            env=env, cwd=workspace, stdout=output, stderr=subprocess.STDOUT, start_new_session=True,
        )
        try:
            code = child.wait(timeout=900)
        except subprocess.TimeoutExpired:
            os.killpg(child.pid, signal.SIGTERM)
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGKILL)
                child.wait()
            code = 124
    print(f"{task} {log.stem} exit={code}", flush=True)
    return code, round((time.monotonic() - start) * 1000)


def phase(workspace, task):
    path = workspace / "docs" / task / "STATE.json"
    return json.loads(path.read_text()).get("phase") if path.is_file() else None


def awaiting_approval(workspace, task):
    log = workspace / "approval-status.log"
    if not (workspace / ".asdlc/checkpoints.sqlite").is_file():
        return False
    if log.exists():
        log.unlink()
    code, _ = invoke(workspace, KIT, task, ["--status"], log)
    return code == 0 and "awaiting_approval" in log.read_text()


def copy_checkpoint(source, target):
    """Use SQLite's backup API so committed WAL state travels with each copy."""
    with sqlite3.connect(source) as original, sqlite3.connect(target) as copy:
        original.backup(copy)


def approved_inputs(workspace, task):
    docs = workspace / "docs" / task
    included = [docs / name for name in (
        "PRD.md", "PLAN.md", "ADR.md", "SPECIFICATIONS.md", "TEST_STRATEGY.md", "CODEBASE_CONTEXT.md",
    )]
    included.extend(sorted((docs / "specs").rglob("*")))
    return {str(path.relative_to(docs)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in included if path.is_file()}


def runtime_variant(root, group):
    target = root / "variants" / group
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        from tempfile import TemporaryDirectory

        with TemporaryDirectory(dir=target.parent) as scratch:
            build = Path(scratch) / group
            build.mkdir()
            for directory in ("runtime", ".claude"):
                shutil.copytree(KIT / directory, build / directory, ignore=shutil.ignore_patterns("__pycache__"))
            for patch in {"A": "", "B": "B", "C": "BC", "D": "BD", "E": "BCD"}[group]:
                subprocess.run(
                    ["patch", "--batch", "--forward", "-p1", "-i", str(KIT / "docs/freehand" / f"{patch}.patch")],
                    cwd=build, check=True, stdout=subprocess.DEVNULL,
                )
            build.rename(target)
    return target


def prepare(root, task, group, number):
    original = root / "plans" / task
    if not awaiting_approval(original, task):
        raise ValueError(f"{task} has no paused plan")
    target = root / "trials" / f"{group}{number}" / task
    if target.exists():
        raise ValueError(f"Trial already exists: {target}")
    runtime = runtime_variant(root, group)
    shutil.copytree(original, target, ignore=shutil.ignore_patterns("checkpoints.sqlite*"))
    database = Path(".asdlc/checkpoints.sqlite")
    copy_checkpoint(original / database, target / database)
    role = ".claude/agents/developer-agent.md"
    if (runtime / role).read_bytes() != (target / role).read_bytes():
        shutil.copy2(runtime / role, target / role)
        subprocess.run(["git", "-c", "user.name=ASDLC Benchmark", "-c", "user.email=benchmark@localhost",
                        "-c", "commit.gpgsign=false", "commit", "-m", "Set benchmark developer instructions",
                        "--", role], cwd=target, check=True, stdout=subprocess.DEVNULL)
    if not awaiting_approval(target, task) or approved_inputs(target, task) != approved_inputs(original, task):
        raise ValueError(f"Invalid copy: {target}")
    return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("action", choices=("plan", "prepare", "approve", "resume", "manifest"))
    parser.add_argument("--tasks", type=Path, required=True)
    parser.add_argument("--fixture", type=Path)
    parser.add_argument("--task", action="append")
    parser.add_argument("--groups", default="ABCD")
    parser.add_argument("--round", type=int, choices=(1, 2), default=1)
    args = parser.parse_args()
    root = args.root.resolve()
    tasks = json.loads(args.tasks.read_text())
    if args.action == "manifest":
        entries = []
        setup = json.loads((root / "setup.json").read_text())
        for workspace in sorted((root / "trials").glob("*/*")):
            group, number = workspace.parent.name
            task = workspace.name
            original = root / "plans" / task
            source = runtime_variant(root, group)
            receipts = workspace / "execution-receipts.json"
            attempts = json.loads(receipts.read_text()) if receipts.exists() else []
            docs = workspace / "docs" / task
            terminal_phase = phase(workspace, task)
            log = workspace / "execution.log"
            final_statuses = [line for line in log.read_text().splitlines() if line.startswith("✅ phase=")] if log.is_file() else []
            expected_exit = {"done": 0, "escalated": 1}.get(terminal_phase)
            complete_usage = (
                bool(attempts) and expected_exit is not None
                and attempts[-1]["exit_code"] == expected_exit
                and len(final_statuses) == len(attempts)
                and final_statuses[-1].startswith(f"✅ phase={terminal_phase} ")
            )
            entries.append({
                "arm": group, "repeat": int(number), "task": task,
                "setup": setup["fingerprint"], "inputs": approved_inputs(original, task),
                "prompt_source_sha256": hashlib.sha256(
                    (source / "runtime/nodes/developer.py").read_bytes()
                    + (workspace / ".claude/agents/developer-agent.md").read_bytes()
                ).hexdigest(),
                "docs": str(docs.relative_to(root)),
                "elapsed_ms": sum(attempt["elapsed_ms"] for attempt in attempts),
                "usage_complete": complete_usage,
                "planning_metrics": len(load_metrics(original / "docs" / task)),
            })
        write_json(root / "manifest.json", {"tasks": list(tasks), "trials": entries})
        return
    if args.action == "plan":
        if args.fixture is None:
            parser.error("--fixture is required for planning")
        for task in args.task or tasks:
            workspace = root / "plans" / task
            if awaiting_approval(workspace, task):
                continue
            if not workspace.exists():
                workspace.parent.mkdir(parents=True, exist_ok=True)
                subprocess.run(["git", "clone", "--no-local", str(args.fixture), str(workspace)], check=True)
            action = ["--resume"] if phase(workspace, task) else [tasks[task], "--provider", "codex", "--no-specs"]
            code, elapsed = invoke(workspace, KIT, task, action, workspace / "planning.log")
            write_json(workspace / "planning-receipt.json", {"exit_code": code, "elapsed_ms": elapsed})
        return
    for index, task in enumerate(tasks):
        if args.task and task not in args.task:
            continue
        offset = index % len(args.groups)
        for group in args.groups[offset:] + args.groups[:offset]:
            if args.action == "prepare":
                prepare(root, task, group, args.round)
                continue
            workspace = root / "trials" / f"{group}{args.round}" / task
            original = root / "plans" / task
            if approved_inputs(workspace, task) != approved_inputs(original, task):
                raise ValueError(f"Approved inputs changed: {workspace}")
            if phase(workspace, task) in {"done", "escalated"}:
                continue
            receipts = workspace / "execution-receipts.json"
            attempts = json.loads(receipts.read_text()) if receipts.exists() else []
            code, elapsed = invoke(workspace, runtime_variant(root, group), task, ["--" + args.action],
                                   workspace / "execution.log")
            attempts.append({"exit_code": code, "elapsed_ms": elapsed})
            write_json(receipts, attempts)


if __name__ == "__main__":
    main()
