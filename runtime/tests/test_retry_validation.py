from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from runtime import recovery


def snapshot(**overrides):
    state = {
        "phase": "escalated", "approved": True, "base_sha": "abc", "specs": True,
        "spec_hash": "frozen", "validation": {
            "spec": {"passed": False, "exit_code": 127,
                     "output": "/bin/sh: python: command not found\n"},
        },
    }
    state.update(overrides)
    return SimpleNamespace(values=state, next=(), config={"configurable": {"thread_id": "demo"}})


@pytest.mark.asyncio
async def test_retry_validation_routes_to_gate(tmp_path, monkeypatch):
    monkeypatch.setattr(recovery, "contract_sha256", lambda docs: "frozen")
    graph = SimpleNamespace(aupdate_state=AsyncMock(return_value="checkpoint"),
                            ainvoke=AsyncMock(return_value={"phase": "done"}))
    saved = snapshot()
    assert await recovery.retry_validation(graph, saved, tmp_path) == {"phase": "done"}
    graph.aupdate_state.assert_awaited_once_with(
        saved.config, {"failing_agents": ["reviewer", "qa"]}, as_node="developer",
    )
    graph.ainvoke.assert_awaited_once_with(None, "checkpoint")


@pytest.mark.asyncio
async def test_retry_validation_accepts_registry_timeout(tmp_path, monkeypatch):
    monkeypatch.setattr(recovery, "contract_sha256", lambda docs: "frozen")
    graph = SimpleNamespace(aupdate_state=AsyncMock(), ainvoke=AsyncMock())
    saved = snapshot(validation={recovery.SPEC_INVALID: {
        "command": recovery.SPEC_INVALID, "exit_code": -1, "passed": False,
        "output": "app exited early: ghcr.io/astral-sh/uv: failed to authorize: DeadlineExceeded",
    }})
    await recovery.retry_validation(graph, saved, tmp_path)
    graph.aupdate_state.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"approved": False},
    {"acceptance": {"failed": {"passed": False}}},
    {"validation": {"test": {"passed": False, "exit_code": 1, "output": "assertion failed"}}},
    {"validation": {"test": {"passed": False, "exit_code": 127, "output": "other: not found"}}},
    {"spec_hash": "changed"},
])
async def test_retry_validation_rejects_unsafe_failures(tmp_path, monkeypatch, changes):
    monkeypatch.setattr(recovery, "contract_sha256", lambda docs: "frozen")
    graph = SimpleNamespace(aupdate_state=AsyncMock(), ainvoke=AsyncMock())
    with pytest.raises(ValueError):
        await recovery.retry_validation(graph, snapshot(**changes), tmp_path)
    graph.aupdate_state.assert_not_awaited()
