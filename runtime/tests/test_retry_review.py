from dataclasses import replace

import pytest
from langgraph.types import Command

from runtime.checkpoint import open_checkpointer
from runtime.claude_runner import AgentResult
from runtime.graph import build_graph
from runtime.recovery import retry_review
from runtime.state import new_state
from runtime.tests.test_recovery import THREAD, write_contract


@pytest.mark.asyncio
async def test_retry_review_runs_fresh_gates_once(temp_config, monkeypatch):
    from runtime.nodes import validate

    config = replace(temp_config, max_iterations=1)
    docs = write_contract(config)
    monkeypatch.setattr("runtime.nodes.developer.head_sha", lambda root: "base")
    monkeypatch.setattr(validate, "public_checks", lambda state, config: {
        "test": {"passed": True, "exit_code": 0, "command": "true", "output": ""}
    })
    calls = []
    repaired = False

    async def runner(node, prompt, config):
        calls.append(node)
        if node == "acceptance":
            (docs / "ACCEPTANCE.md").write_text("Acceptance: true\n")
        return AgentResult(status="NEEDS_FIX" if node == "reviewer" and not repaired else "APPROVED")

    async with open_checkpointer(config) as cp:
        graph = build_graph(config, runner=runner, checkpointer=cp)
        await graph.ainvoke(new_state("demo", "build", specs=True), THREAD)
        failed = await graph.ainvoke(Command(resume="approve"), THREAD)
        assert failed["phase"] == "escalated"
        assert failed["verdicts"]["reviewer"] == "NEEDS_FIX"
        assert failed["verdicts"]["qa"] == "APPROVED"
        calls.clear()
        repaired = True
        result = await retry_review(graph, await graph.aget_state(THREAD), docs, config.max_iterations)
        assert result["phase"] == "done"
        assert result["review_retry_used"] and result["base_sha"] == "base"
        assert calls == ["developer", "reviewer", "qa"] or (
            calls[0] == "developer" and sorted(calls[1:]) == ["qa", "reviewer"])
        assert result["acceptance"]["true"]["passed"]
        with pytest.raises(ValueError):
            await retry_review(graph, await graph.aget_state(THREAD), docs, config.max_iterations)
