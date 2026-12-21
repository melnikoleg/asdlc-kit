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
async def test_retry_exhausted_developer_validation_after_review(temp_config, monkeypatch):
    from runtime.nodes import validate

    config = replace(temp_config, max_iterations=1)
    docs = write_contract(config)
    monkeypatch.setattr("runtime.nodes.developer.head_sha", lambda root: "base")
    count = 0
    repaired = False
    calls = []

    def checks(state, config):
        nonlocal count
        count += 1
        passed = count == 1 or repaired
        return {"test": {"passed": passed, "exit_code": 0 if passed else 1,
                         "command": "pytest", "output": "" if passed else "assertion failed",
                         "stage": "validation"}}

    monkeypatch.setattr(validate, "public_checks", checks)

    async def runner(node, prompt, config):
        calls.append(node)
        if node == "acceptance":
            (docs / "ACCEPTANCE.md").write_text("Acceptance: true\n")
        return AgentResult(status="NEEDS_FIX" if node == "reviewer" and not repaired else "APPROVED")

    async with open_checkpointer(config) as cp:
        graph = build_graph(config, runner=runner, checkpointer=cp)
        await graph.ainvoke(new_state("demo", "build", specs=True), THREAD)
        failed = await graph.ainvoke(Command(resume="approve"), THREAD)
        assert failed["phase"] == "escalated" and failed["failing_agents"] == ["developer"]
        assert failed["verdicts"]["qa"] == "APPROVED"
        saved = await graph.aget_state(THREAD)
        source = docs / "specs" / "test_behavior.py"
        original = source.read_bytes()
        source.write_text("changed")
        with pytest.raises(ValueError, match="contract changed"):
            await retry_review(graph, saved, docs, config.max_iterations)
        source.write_bytes(original)
        repaired = True
        calls.clear()
        result = await retry_review(graph, saved, docs, config.max_iterations)
        assert result["phase"] == "done" and result["review_retry_used"]
        assert calls[0] == "developer" and sorted(calls[1:]) == ["qa", "reviewer"]
        assert result["acceptance"]["true"]["passed"]


@pytest.mark.asyncio
async def test_retry_developer_without_prior_review_is_rejected(temp_config, monkeypatch):
    from runtime.nodes import validate

    config = replace(temp_config, max_iterations=1)
    docs = write_contract(config)
    monkeypatch.setattr("runtime.nodes.developer.head_sha", lambda root: "base")
    monkeypatch.setattr(validate, "public_checks", lambda state, config: {
        "test": {"passed": False, "exit_code": 1, "command": "pytest",
                 "output": "assertion failed", "stage": "validation"}
    })

    async def runner(node, prompt, config):
        if node == "acceptance":
            (docs / "ACCEPTANCE.md").write_text("Acceptance: true\n")
        return AgentResult(status="APPROVED")

    async with open_checkpointer(config) as cp:
        graph = build_graph(config, runner=runner, checkpointer=cp)
        await graph.ainvoke(new_state("demo", "build", specs=True), THREAD)
        failed = await graph.ainvoke(Command(resume="approve"), THREAD)
        assert failed["phase"] == "escalated"
        with pytest.raises(ValueError, match="prior review and QA"):
            await retry_review(graph, await graph.aget_state(THREAD), docs, config.max_iterations)
