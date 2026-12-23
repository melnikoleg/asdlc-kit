import pytest
from langgraph.types import Command

from runtime.checkpoint import open_checkpointer
from runtime.claude_runner import AgentResult
from runtime.graph import build_graph
from runtime.nodes.acceptance import ACCEPTANCE_TAMPERED, read_acceptance
from runtime.recovery import refresh_spec_preflight
from runtime.state import new_state
from runtime.tests.test_recovery import THREAD, write_contract


@pytest.mark.asyncio
async def test_refresh_freezes_current_acceptance_and_blocks_later_mutation(temp_config, monkeypatch):
    from runtime.nodes import validate

    docs = write_contract(temp_config)
    monkeypatch.setattr("runtime.nodes.developer.head_sha", lambda root: "base")
    monkeypatch.setattr(validate, "public_checks", lambda state, config: {
        "test": {"passed": True, "exit_code": 0, "command": "true", "output": ""}
    })
    author_count = 0

    async def runner(node, prompt, config):
        nonlocal author_count
        if node == "acceptance":
            author_count += 1
            (docs / "ACCEPTANCE.md").write_text(f"Acceptance: true # version {author_count}\n")
        if node == "developer":
            (docs / "ACCEPTANCE.md").write_text("Acceptance: true # changed after approval\n")
        return AgentResult(status="APPROVED")

    async with open_checkpointer(temp_config) as cp:
        graph = build_graph(temp_config, runner=runner, checkpointer=cp)
        await graph.ainvoke(new_state("demo", "build", specs=True), THREAD)
        (docs / "specs" / "test_behavior.py").write_text("def test_behavior():\n    assert True\n")
        await refresh_spec_preflight(graph, await graph.aget_state(THREAD), docs)
        assert author_count == 2
        _, approved_hash = read_acceptance(docs)
        result = await graph.ainvoke(Command(resume="approve"), THREAD)
        assert result["acceptance_hash"] == approved_hash
        assert result["phase"] == "escalated"
        assert not result["acceptance"][ACCEPTANCE_TAMPERED]["passed"]
        assert "true # changed" not in result["acceptance"]


@pytest.mark.asyncio
async def test_approval_rejects_acceptance_removed_while_paused(temp_config):
    docs = write_contract(temp_config)
    (docs / "ACCEPTANCE.md").write_text("Acceptance: true\n")

    async def runner(node, prompt, config):
        return AgentResult(status="APPROVED")

    async with open_checkpointer(temp_config) as cp:
        graph = build_graph(temp_config, runner=runner, checkpointer=cp)
        await graph.ainvoke(new_state("demo", "build", specs=True), THREAD)
        (docs / "ACCEPTANCE.md").unlink()
        result = await graph.ainvoke(Command(resume="approve"), THREAD)
        assert result["phase"] == "escalated" and not result["approved"]
        assert "Cannot freeze held-out" in result["approval_error"]
