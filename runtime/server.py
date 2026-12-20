"""Optional FastAPI server exposing the pipeline as a service.

Run with::

    pip install 'asdlc-runtime[server]'
    uvicorn runtime.server:app

Endpoints:
    POST /pipelines               {"issue", "requirement"} → start, returns pause/interrupt
    POST /pipelines/{issue}/approve  {"decision": "approve"|"cancel"} → resume
    POST /pipelines/{issue}/resume   → resume from the last checkpoint
    GET  /pipelines/{issue}       → current state snapshot

A single checkpointer is opened for the app's lifetime, so approvals can land
on a different request than the one that started the pipeline (durable resume).
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from langgraph.types import Command
from pydantic import BaseModel, Field

from .checkpoint import open_checkpointer
from .config import configure_providers, load_config
from .dashboard import build_dashboard_data, render_html
from .graph import build_graph
from .recovery import retry_spec_author, retry_spec_preflight
from .state import new_state, validate_issue
from .worktrees import cleanup_checkout, issue_lock, saved_checkout, start_checkout

_config = load_config()
_state: dict[str, Any] = {}


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with open_checkpointer(_config) as cp:
        _state["checkpointer"] = cp
        yield
    _state.clear()


app = FastAPI(title="asdlc-runtime", lifespan=lifespan)


class StartRequest(BaseModel):
    issue: str
    requirement: str
    worktree: str | None = None
    devops: bool = False
    specs: bool = False
    skill_cache: bool = False
    skill_cache_match: str = "exact"
    provider: str | None = None
    agent_providers: dict[str, str] = Field(default_factory=dict)


class ApproveRequest(BaseModel):
    decision: str = "approve"


def _thread(issue: str) -> dict[str, Any]:
    return {"configurable": {"thread_id": issue}}


def _shape(result: dict[str, Any]) -> dict[str, Any]:
    interrupts = result.get("__interrupt__")
    if interrupts:
        return {
            "status": "awaiting_approval",
            "interrupt": [getattr(i, "value", i) for i in interrupts],
            "worktree": result.get("worktree"),
        }
    return {
        "status": result.get("phase"),
        "worktree": result.get("worktree"),
        "provider": result.get("provider"),
        "skill_cache": result.get("skill_cache", False),
        "skill_cache_status": result.get("skill_cache_status"),
        "agent_providers": result.get("agent_providers", {}),
        "iteration": result.get("iteration", 0),
        "failing_agents": result.get("failing_agents", []),
        "artifacts": result.get("artifacts", []),
    }


@app.post("/pipelines")
async def start(req: StartRequest) -> dict[str, Any]:
    try:
        config = configure_providers(_config, req.provider, req.agent_providers)
        initial = new_state(req.issue, req.requirement, devops=req.devops, specs=req.specs,
                            provider=config.provider, agent_providers=config.agent_providers,
                            skill_cache=req.skill_cache, skill_cache_full=req.skill_cache,
                            skill_cache_match=req.skill_cache_match)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    config = replace(config, skill_cache_full=req.skill_cache,
                     skill_cache_match=req.skill_cache_match)
    try:
        with issue_lock(config, req.issue):
            thread = _thread(req.issue)
            cp = _state["checkpointer"]
            snapshot = await build_graph(config, checkpointer=cp).aget_state(thread)
            if snapshot.values:
                raise HTTPException(status_code=409, detail="pipeline already exists")
            config, owns = start_checkout(config, req.issue, req.worktree)
            if owns or (config.repo_root / ".git").is_file():
                initial.update(worktree=str(config.repo_root), owns_worktree=owns)
            result = await build_graph(config, checkpointer=cp).ainvoke(initial, thread)
            cleanup_checkout(config, result)
            return _shape(result)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (OSError, RuntimeError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


async def _graph_for_saved(issue: str, *, require=True):
    """Rebuild routing from checkpointed choices; requests never cross-contaminate."""
    probe = build_graph(_config, checkpointer=_state["checkpointer"])
    snapshot = await probe.aget_state(_thread(issue))
    if not snapshot.values:
        raise HTTPException(status_code=404, detail="pipeline not found")
    config = configure_providers(
        _config, snapshot.values.get("provider", "claude"),
        snapshot.values.get("agent_providers", {}), replace_overrides=True,
    )
    config = replace(config, skill_cache_full=bool(snapshot.values.get("skill_cache_full", False)),
                     skill_cache_match=snapshot.values.get("skill_cache_match", "exact"))
    config = saved_checkout(config, snapshot.values, require=require)
    return build_graph(config, checkpointer=_state["checkpointer"]), snapshot


@app.post("/pipelines/{issue}/approve")
async def approve(issue: str, req: ApproveRequest) -> dict[str, Any]:
    if req.decision not in {"approve", "cancel"}:
        raise HTTPException(status_code=400, detail="invalid decision")
    try:
        with issue_lock(_config, issue):
            graph, snapshot = await _graph_for_saved(issue)
            if not any(task.interrupts for task in snapshot.tasks) or "approval" not in snapshot.next:
                raise HTTPException(status_code=409, detail="pipeline is not awaiting approval")
            result = await graph.ainvoke(Command(resume=req.decision), _thread(issue))
            cleanup_checkout(_config, result)
            return _shape(result)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (OSError, RuntimeError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/pipelines/{issue}/resume")
async def resume(issue: str) -> dict[str, Any]:
    try:
        with issue_lock(_config, issue):
            graph, snapshot = await _graph_for_saved(issue, require=False)
            if not snapshot.next or "approval" in snapshot.next:
                return {"next": list(snapshot.next), **_shape(snapshot.values)}
            graph, _ = await _graph_for_saved(issue)
            result = await graph.ainvoke(None, _thread(issue))
            cleanup_checkout(_config, result)
            return _shape(result)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (OSError, RuntimeError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/pipelines/{issue}/retry-spec-preflight")
async def retry_preflight(issue: str) -> dict[str, Any]:
    try:
        validate_issue(issue)
        with issue_lock(_config, issue):
            graph, snapshot = await _graph_for_saved(issue)
            config = saved_checkout(_config, snapshot.values)
            result = await retry_spec_preflight(graph, snapshot, config.docs_for(issue))
            cleanup_checkout(config, result)
            return _shape(result)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (OSError, RuntimeError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/pipelines/{issue}/retry-spec-author")
async def retry_author(issue: str) -> dict[str, Any]:
    try:
        validate_issue(issue)
        with issue_lock(_config, issue):
            graph, snapshot = await _graph_for_saved(issue)
            config = saved_checkout(_config, snapshot.values)
            result = await retry_spec_author(graph, snapshot)
            cleanup_checkout(config, result)
            return _shape(result)
    except (ValueError, OSError, RuntimeError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/pipelines/{issue}")
async def status(issue: str) -> dict[str, Any]:
    try:
        validate_issue(issue)
        _, snapshot = await _graph_for_saved(issue, require=False)
        cleanup_checkout(_config, snapshot.values, pending=bool(snapshot.next))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (OSError, RuntimeError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"next": list(snapshot.next), **_shape(snapshot.values)}


@app.get("/metrics")
async def metrics() -> dict[str, Any]:
    """Aggregated usage metrics (JSON) across all pipelines."""
    return build_dashboard_data(_config)


@app.get("/dashboard", response_class=HTMLResponse)
async def dashboard() -> str:
    """Rendered usage dashboard: agents used, tokens, cost and timing."""
    return render_html(build_dashboard_data(_config))
