from dataclasses import replace

import pytest
from langgraph.types import Command

from runtime.checkpoint import open_checkpointer
from runtime.claude_runner import AgentResult
from runtime.graph import build_graph
from runtime.recovery import retry_validation
from runtime.state import new_state
from runtime.tests.test_recovery import THREAD, write_contract


@pytest.mark.asyncio
async def test_validation_retry_rechecks_previously_approved_reviewers(temp_config, monkeypatch):
    from runtime.nodes import validate

    config = replace(temp_config, max_iterations=1)
    docs = write_contract(config)
    monkeypatch.setattr("runtime.nodes.developer.head_sha", lambda root: "base")
    repaired = False

    def checks(state, config):
        return {"spec": {"command": "python", "passed": repaired, "exit_code": 0 if repaired else 127,
                         "output": "" if repaired else "/bin/sh: python: command not found"}}

    monkeypatch.setattr(validate, "public_checks", checks)
    calls = []

    async def runner(node, prompt, config):
        calls.append(node)
        if node == "acceptance":
            (docs / "ACCEPTANCE.md").write_text("Acceptance: true\n")
        return AgentResult(status="APPROVED")

    async with open_checkpointer(config) as cp:
        graph = build_graph(config, runner=runner, checkpointer=cp)
        initial = new_state("demo", "build", specs=True)
        initial["verdicts"] = {"reviewer": "APPROVED", "qa": "APPROVED"}
        await graph.ainvoke(initial, THREAD)
        failed = await graph.ainvoke(Command(resume="approve"), THREAD)
        assert failed["phase"] == "escalated"
        calls.clear()
        repaired = True
        result = await retry_validation(graph, await graph.aget_state(THREAD), docs)
        assert result["phase"] == "done"
        assert sorted(calls) == ["qa", "reviewer"]
        assert result["acceptance"]["true"]["passed"]
