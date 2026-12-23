import pytest
from langgraph.types import Command

from runtime.checkpoint import open_checkpointer
from runtime.claude_runner import AgentResult
from runtime.graph import build_graph
from runtime.recovery import refresh_spec_preflight
from runtime.specifications import contract_sha256
from runtime.state import new_state
from runtime.tests.test_recovery import THREAD, write_contract


@pytest.mark.asyncio
async def test_refresh_rechecks_and_pauses_for_new_approval(temp_config):
    docs = write_contract(temp_config)
    calls = []

    async def runner(node, prompt, config):
        calls.append(node)
        if node == "acceptance":
            (docs / "ACCEPTANCE.md").write_text("Acceptance: true\n")
        return AgentResult(status="APPROVED")

    async with open_checkpointer(temp_config) as cp:
        graph = build_graph(temp_config, runner=runner, checkpointer=cp)
        initial = new_state("demo", "build", specs=True, provider="codex",
                            agent_providers={"acceptance": "claude"})
        await graph.ainvoke(initial, THREAD)
        paused = await graph.aget_state(THREAD)
        old_hash = paused.values["spec_hash"]
        with pytest.raises(ValueError, match="has not changed"):
            await refresh_spec_preflight(graph, paused, docs)
        (docs / "specs" / "test_behavior.py").write_text("def test_behavior():\n    assert True\n")
        calls.clear()
        result = await refresh_spec_preflight(graph, paused, docs)
        refreshed = await graph.aget_state(THREAD)
        assert "__interrupt__" in result and refreshed.next == ("approval",)
        assert refreshed.values["spec_hash"] == contract_sha256(docs) != old_hash
        assert refreshed.values["provider"] == "codex"
        assert refreshed.values["agent_providers"] == {"acceptance": "claude"}
        assert calls == ["acceptance"]
        assert not refreshed.values.get("approved")
        await graph.ainvoke(Command(resume="cancel"), THREAD)
        with pytest.raises(ValueError, match="not paused"):
            await refresh_spec_preflight(graph, await graph.aget_state(THREAD), docs)


@pytest.mark.asyncio
async def test_refresh_rejects_invalid_contract(temp_config):
    docs = write_contract(temp_config)
    (docs / "ACCEPTANCE.md").write_text("Acceptance: true\n")

    async def runner(node, prompt, config):
        return AgentResult(status="APPROVED")

    async with open_checkpointer(temp_config) as cp:
        graph = build_graph(temp_config, runner=runner, checkpointer=cp)
        await graph.ainvoke(new_state("demo", "build", specs=True), THREAD)
        paused = await graph.aget_state(THREAD)
        (docs / "SPECIFICATIONS.md").write_text("invalid")
        with pytest.raises(ValueError, match="preflight failed"):
            await refresh_spec_preflight(graph, paused, docs)
        assert (await graph.aget_state(THREAD)).config == paused.config


@pytest.mark.asyncio
async def test_refresh_revised_failed_preflight_requires_new_approval(temp_config):
    from runtime.recovery import retry_spec_preflight

    docs = write_contract(temp_config)
    spec = docs / "SPECIFICATIONS.md"
    spec.write_text(spec.read_text().replace("Then:", "Invalid:"))
    calls = []

    async def runner(node, prompt, config):
        calls.append(node)
        if node == "acceptance":
            (docs / "ACCEPTANCE.md").write_text("Acceptance: true\n")
        return AgentResult(status="APPROVED", artifacts=[])

    async with open_checkpointer(temp_config) as cp:
        graph = build_graph(temp_config, runner=runner, checkpointer=cp)
        await graph.ainvoke(new_state("demo", "build", specs=True), THREAD)
        failed = await graph.aget_state(THREAD)
        assert failed.values["phase"] == "escalated"
        with pytest.raises(ValueError, match="changed"):
            await refresh_spec_preflight(graph, failed, docs)
        spec.write_text(spec.read_text().replace("Invalid:", "When:"))
        with pytest.raises(ValueError, match="preflight failed"):
            await refresh_spec_preflight(graph, failed, docs)
        spec.write_text(spec.read_text().replace("When: result", "Then: result"))
        with pytest.raises(ValueError, match="changed"):
            await retry_spec_preflight(graph, failed, docs)
        result = await refresh_spec_preflight(graph, failed, docs)
        paused = await graph.aget_state(THREAD)
        assert "__interrupt__" in result and paused.next == ("approval",)
        assert paused.values["spec_hash"] == contract_sha256(docs)
        assert calls.count("acceptance") == 1 and "developer" not in calls
        assert not paused.values.get("approved")
