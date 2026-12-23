"""Shared helpers for graph nodes (DRY)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Awaitable, Callable, Protocol

from ..claude_runner import AgentResult
from ..config import Config
from ..metrics import build_metric, write_metrics
from ..state import PipelineState, Phase, mirror_to_disk, now_iso


class Runner(Protocol):
    """Callable that runs an agent node and returns its verdict.

    Matches :func:`runtime.claude_runner.run_agent`; tests substitute a mock.
    """

    def __call__(self, node: str, prompt: str, config: Config) -> Awaitable[AgentResult]:
        ...


def base_update(
    state: PipelineState,
    phase: Phase,
    config: Config,
    metric: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Phase transition + STATE.json/METRICS.json mirror, as a partial update.

    ``metric`` (if given) is this node's usage record: it is returned as a
    reducer delta AND folded into the on-disk metrics mirror. The mirror uses
    ``state``'s already-merged metric list plus this delta, so it stays complete
    without the review fan-out racing on the file (review nodes don't mirror).
    """
    update: dict[str, Any] = {"phase": phase, "updated_at": now_iso()}
    if metric is not None:
        update["metrics"] = [metric]
    docs = config.docs_for(state["issue"])
    # Mirror using the post-transition view so STATE.json reflects this node.
    mirror_to_disk({**state, **update}, docs)
    all_metrics = list(state.get("metrics", [])) + ([metric] if metric else [])
    if all_metrics:
        write_metrics(all_metrics, docs)
    return update


def planning_error(node: str, result: AgentResult) -> str | None:
    """Why a planning agent's verdict must stop the run before approval, if it does."""
    if result.status == "APPROVED":
        return None
    issues = "; ".join(str(issue) for issue in result.issues)
    return f"{node}-agent returned {result.status}" + (f": {issues}" if issues else "")


def route_planning(next_node: str) -> Callable[[PipelineState], str]:
    """Conditional edge: ``next_node``, or 'escalate' once planning has failed."""
    return lambda state: "escalate" if state.get("planning_error") else next_node


def make_generative_node(
    node: str,
    phase: Phase,
    build_prompt: Callable[[PipelineState, Config], str],
    config: Config,
    runner: Runner,
    check: Callable[[Path], str | None] = lambda docs: None,
) -> Callable[[PipelineState], Awaitable[dict[str, Any]]]:
    """Factory for an LLM-backed node that runs one agent and records its verdict.

    ``check`` rejects an approved artifact that the runtime itself cannot use.
    """

    async def _node(state: PipelineState) -> dict[str, Any]:
        prompt = build_prompt(state, config)
        result = await runner(node, prompt, config)
        error = planning_error(node, result)
        if not error:
            error = check(config.docs_for(state["issue"]))
            if error:
                result.status = "NEEDS_FIX"
        metric = build_metric(node, result.status, result.usage, state.get("iteration", 0))
        update = base_update({**state, "planning_error": error}, phase, config, metric=metric)
        update["planning_error"] = error
        update["verdicts"] = {node: result.status}
        update["artifacts"] = result.artifacts  # reducer union-appends
        return update

    return _node


def make_review_node(
    node: str,
    build_prompt: Callable[[PipelineState, Config], str],
    config: Config,
    runner: Runner,
) -> Callable[[PipelineState], Awaitable[dict[str, Any]]]:
    """Factory for a parallel review node.

    The reviewer runs on every pass: each one follows a developer change, so an
    earlier approval covers a stale diff. Other nodes run on the first pass or
    when listed in ``failing_agents``, and otherwise keep their verdict.

    Does not mutate ``phase`` or mirror STATE.json: those are owned by the
    downstream ``aggregate`` node to avoid concurrent-write races during fan-out.
    """

    async def _node(state: PipelineState) -> dict[str, Any]:
        prior = state.get("verdicts", {}).get(node)
        failing = state.get("failing_agents", [])
        # ponytail: qa/devops verdicts can be stale after a reviewer fix; re-run them too if that bites.
        should_run = node == "reviewer" or prior is None or node in failing
        if not should_run:
            return {"verdicts": {node: prior}}
        result = await runner(node, build_prompt(state, config), config)
        metric = build_metric(node, result.status, result.usage, state.get("iteration", 0))
        return {
            "verdicts": {node: result.status},
            "artifacts": result.artifacts,
            "metrics": [metric],
        }

    return _node
