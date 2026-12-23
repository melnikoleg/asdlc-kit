"""Command-line entry point.

    # Start a pipeline (runs up to the approval gate, then pauses)
    python -m runtime.cli demo-feature "Build a TODO REST API"

    # Approve (or cancel) the paused pipeline
    python -m runtime.cli demo-feature --approve
    python -m runtime.cli demo-feature --cancel

    # Resume after a crash, continuing from the last checkpoint
    python -m runtime.cli demo-feature --resume

The thread id is the issue name, so resume/approve work across processes —
the durable checkpointer reloads exactly where the pipeline left off.
"""

from __future__ import annotations

import argparse
from dataclasses import replace
import asyncio
import json
import shutil
import sys

from langgraph.types import Command

from .checkpoint import open_checkpointer
from .config import configure_providers, load_config, parse_agent_provider_args, required_providers
from .graph import build_graph
from .recovery import retry_spec_author, retry_spec_preflight, retry_validation, retry_review, refresh_spec_preflight
from .specifications import SpecificationError, load_specifications
from .state import new_state, validate_issue
from .worktrees import (
    cleanup_checkout, issue_lock, merge_steps, saved_checkout, start_checkout, uncommitted_files,
)


def _print_approval(state: dict, docs) -> None:
    """One line per criterion, suspicious specs first, then the documents."""
    if state.get("specs"):
        baseline = state.get("spec_baseline") or {}
        rows = []
        try:
            for spec in load_specifications(docs):
                results = [baseline.get(f"{spec.ac_id}: {cmd}", "not run") for cmd in spec.commands]
                flagged = "green" in results
                note = " (passes before any code: regression check or empty test?)" if flagged else ""
                rows.append((not flagged, f"{'⚠' if flagged else '•'} {spec.ac_id}: {spec.then} "
                                          f"[{', '.join(dict.fromkeys(results))}]{note}"))
        except SpecificationError as exc:
            print(f"Specifications changed and are now invalid: {exc}")
        for _, line in sorted(rows, key=lambda row: row[0]):
            print(line)
    else:
        print("Executable specifications: off")
    for name in ("PRD", "PLAN", "ADR", "SPECIFICATIONS"):
        if (docs / f"{name}.md").is_file():
            print(f"{name.capitalize() if name == 'PLAN' else name}: {docs / name}.md")
    print(f"Next: asdlc-runtime {state['issue']} --approve or --cancel")


def _print_result(state: dict, docs) -> None:
    """Why the run stopped, or what passed and how to take the change."""
    if state.get("phase") != "done":
        escalation = docs / "ESCALATION.md"
        if escalation.is_file():
            for line in escalation.read_text(encoding="utf-8").splitlines():
                if line.startswith("- Reason: "):
                    print(line.removeprefix("- "))
            print(f"Details: {escalation}")
        return
    for label, key in (("Checks", "validation"), ("Held-out acceptance", "acceptance")):
        results = state.get(key, {}).values()
        print(f"{label}: {sum(bool(r.get('passed')) for r in results)}/{len(results)} passed")
    for step in merge_steps(state):
        print(step)


def _print_final(state: dict) -> None:
    phase = state.get("phase")
    print(f"\n✅ phase={phase} iteration={state.get('iteration', 0)}")
    if state.get("failing_agents"):
        print(f"   failing: {', '.join(state['failing_agents'])}")
    for artifact in state.get("artifacts", []):
        print(f"   • {artifact}")


async def _run(args: argparse.Namespace) -> int:
    try:
        config = load_config()
        issue = validate_issue(args.issue)
        followup = (args.approve or args.cancel or args.resume or args.status
                    or args.retry_spec_preflight or args.retry_spec_author or args.retry_validation or args.retry_review or args.refresh_spec_preflight)
        if followup and (args.provider or args.agent_provider):
            raise ValueError("provider cannot be changed on a follow-up; start a new issue")
        if followup and args.requirement:
            raise ValueError("a requirement is only accepted when starting a pipeline")
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.status:
        return await _run_locked(args, config, issue, followup)
    with issue_lock(config, issue):
        return await _run_locked(args, config, issue, followup)


async def _run_locked(args, config, issue, followup):
    thread = {"configurable": {"thread_id": issue}}
    if followup and config.checkpoint_backend == "sqlite" and not config.sqlite_path.is_file():
        print(f"error: pipeline {issue!r} does not exist", file=sys.stderr)
        return 2

    async with open_checkpointer(config) as cp:
        snapshot = await build_graph(config, checkpointer=cp).aget_state(thread)
        if followup and not snapshot.values:
            print(f"error: pipeline {issue!r} does not exist", file=sys.stderr)
            return 2
        if not followup and snapshot.values:
            print(f"error: pipeline {issue!r} already exists. Run asdlc-runtime {issue} --status.",
                  file=sys.stderr)
            return 2

        if followup:
            awaiting_approval = "approval" in snapshot.next and any(
                task.interrupts for task in snapshot.tasks
            )
            state = snapshot.values
            config = saved_checkout(config, state, require=not args.status and (
                bool(snapshot.next) or args.retry_spec_preflight or args.retry_spec_author or args.retry_validation or args.retry_review or args.refresh_spec_preflight))
            if args.status or (args.resume and (awaiting_approval or not snapshot.next)):
                phase = "awaiting_approval" if awaiting_approval else state["phase"]
                cleanup_checkout(config, state, pending=bool(snapshot.next))
                if state.get("worktree"):
                    print(f"Worktree: {state['worktree']}")
                print(f"{issue}: {phase} (provider: {state.get('provider', 'claude')})")
                if state.get("agent_providers"):
                    print(f"Provider overrides: {json.dumps(state['agent_providers'], sort_keys=True)}")
                print(f"Last checkpoint: {snapshot.created_at or state.get('updated_at')}")
                if snapshot.next:
                    print(f"Pending stage: {', '.join(snapshot.next)}")
                if awaiting_approval:
                    _print_approval(state, config.docs_for(issue))
                elif snapshot.next:
                    print(f"Next: asdlc-runtime {issue} --resume after the current run stops")
                elif state.get("spec_error"):
                    print(f"Specification: {state['spec_error']}")
                    if state.get("spec_status") == "NEEDS_FIX":
                        print("Pre-approval author failures may use --retry-spec-author.")
                    else:
                        print("Preflight-only failures may use --retry-spec-preflight.")
                else:
                    _print_result(state, config.docs_for(issue))
                return int(args.resume and not awaiting_approval and phase != "done")

            if (args.approve or args.cancel) and not awaiting_approval:
                print(f"error: pipeline {issue!r} is not waiting for approval", file=sys.stderr)
                return 2

            # Persisted routing wins over any changed environment variables.
            config = configure_providers(
                config, snapshot.values.get("provider", "claude"),
                snapshot.values.get("agent_providers", {}), replace_overrides=True,
            )
            devops = bool(snapshot.values.get("devops"))
            config = replace(config,
                             skill_cache_full=bool(snapshot.values.get("skill_cache_full", False)),
                             skill_cache_match=snapshot.values.get("skill_cache_match", "exact"))
        else:
            try:
                config = configure_providers(
                    config, args.provider, parse_agent_provider_args(args.agent_provider),
                )
            except ValueError as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 2
            devops = args.devops
            config = replace(config, skill_cache_full=bool(args.skill_cache),
                             skill_cache_match=args.skill_cache_match)

        needed = required_providers(config, devops=devops)
        if not args.cancel:
            missing = sorted(name for name in needed if not shutil.which(name))
            if missing:
                print(f"error: missing CLI(s) on PATH: {', '.join(missing)}", file=sys.stderr)
                return 2
        graph = build_graph(config, checkpointer=cp)

        if args.refresh_spec_preflight:
            result = await refresh_spec_preflight(graph, snapshot, config.docs_for(issue))
        elif args.retry_review:
            result = await retry_review(graph, snapshot, config.docs_for(issue), config.max_iterations)
        elif args.retry_validation:
            result = await retry_validation(graph, snapshot, config.docs_for(issue))
        elif args.retry_spec_author:
            result = await retry_spec_author(graph, snapshot)
        elif args.retry_spec_preflight:
            result = await retry_spec_preflight(graph, snapshot, config.docs_for(issue))
        elif args.approve or args.cancel:
            decision = "approve" if args.approve else "cancel"
            result = await graph.ainvoke(Command(resume=decision), thread)
        elif args.resume:
            result = await graph.ainvoke(None, thread)
        else:
            if not args.requirement:
                print("error: a requirement is required to start a pipeline", file=sys.stderr)
                return 2
            try:
                initial = new_state(args.issue, args.requirement, devops=args.devops, specs=args.specs, provider=config.provider, agent_providers=config.agent_providers, skill_cache=args.skill_cache, skill_cache_full=args.skill_cache, skill_cache_match=config.skill_cache_match)
            except ValueError as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 2
            uncommitted = uncommitted_files(config.repo_root)
            config, owns = start_checkout(config, issue)
            if owns and uncommitted:
                print(f"⚠ {len(uncommitted)} uncommitted file(s) may be missing from the issue worktree: "
                      + ", ".join(uncommitted[:5]) + (", ..." if len(uncommitted) > 5 else ""),
                      file=sys.stderr, flush=True)
            if owns or (config.repo_root / ".git").is_file():
                initial.update(worktree=str(config.repo_root), owns_worktree=owns)
            if initial.get("worktree"):
                print(f"Worktree: {config.repo_root}")
            graph = build_graph(config, checkpointer=cp)
            result = await graph.ainvoke(initial, thread)

        if result.get("__interrupt__"):
            print("\n⏸  APPROVAL REQUIRED")
            _print_approval(result, config.docs_for(issue))
            return 0
        cleanup_checkout(config, result)
        _print_final(result)
        _print_result(result, config.docs_for(issue))
        return 0 if result.get("phase") == "done" else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="runtime.cli", description="Run the SDLC pipeline.")
    parser.add_argument("issue", help="kebab-case issue name (also the resume thread id)")
    parser.add_argument("requirement", nargs="?", help="requirement text (to start a pipeline)")
    parser.add_argument("--devops", action="store_true", help="also run devops-agent (Docker/CI)")
    parser.add_argument("--specs", action=argparse.BooleanOptionalAction, default=True,
                        help="executable business specifications, on by default; use --no-specs for small changes")
    parser.add_argument("--skill-cache", action="store_true",
                        help="opt-in trace-grounded compilation and guarded replay for eligible agents")
    parser.add_argument("--skill-cache-match", choices=("exact", "role"), default="exact",
                        help="exact requests only or model-judged same-role candidates")
    parser.add_argument("--provider", choices=("claude", "codex"), default=None,
                        help="default agent CLI (default: ASDLC_PROVIDER or codex)")
    parser.add_argument("--agent-provider", action="append", default=[], metavar="NODE=PROVIDER",
                        help="per-agent override, e.g. developer=codex (repeatable)")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--approve", action="store_true", help="approve a paused pipeline")
    group.add_argument("--cancel", action="store_true", help="cancel a paused pipeline")
    group.add_argument("--resume", action="store_true", help="resume from the last checkpoint")
    group.add_argument("--retry-spec-preflight", action="store_true",
                       help="retry a pre-approval specification preflight failure")
    group.add_argument("--retry-spec-author", action="store_true",
                       help="rerun a specification author that returned NEEDS_FIX before approval")
    group.add_argument("--refresh-spec-preflight", action="store_true",
                       help="recheck revised unapproved specs after preflight failure or while paused for approval")
    group.add_argument("--retry-review", action="store_true",
                       help="retry an exhausted post-approval review once")
    group.add_argument("--retry-validation", action="store_true",
                       help="retry a recognized post-approval validation infrastructure failure")
    group.add_argument("--status", action="store_true", help="show the saved stage and next action")
    args = parser.parse_args(argv)
    try:
        return asyncio.run(_run(args))
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        if not args.status:
            print(f"Check the saved stage: asdlc-runtime {args.issue} --status", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
