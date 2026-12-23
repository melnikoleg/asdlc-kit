import pytest
from langgraph.types import Command

from runtime.checkpoint import open_checkpointer
from runtime.claude_runner import AgentResult
from runtime.graph import build_graph
from runtime.recovery import retry_spec_author, retry_spec_preflight
from runtime.state import new_state


THREAD = {"configurable": {"thread_id": "demo"}}


def write_contract(config):
    docs = config.docs_for("demo")
    (docs / "specs").mkdir(parents=True)
    (docs / "PRD.md").write_text("AC-1: behavior\n")
    (docs / "SPECIFICATIONS.md").write_text(
        "## AC-1\nGiven: state\nWhen: action\nThen: result\n"
        "Spec: python -m pytest docs/demo/specs/test_behavior.py::test_behavior\n"
    )
    (docs / "specs" / "test_behavior.py").write_text("def test_behavior():\n    assert False\n")
    (docs / "PLAN.md").write_text("Validation: true\n")
    return docs


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_retry_preflight_routes_to_held_out_author_and_approval(temp_config, monkeypatch, legacy):
    from runtime.nodes import specification

    docs = write_contract(temp_config)
    original = {p: p.read_bytes() for p in (docs / "PRD.md", docs / "SPECIFICATIONS.md",
                                           docs / "specs" / "test_behavior.py")}
    calls = []

    async def runner(node, prompt, config):
        calls.append(node)
        if node == "acceptance":
            (docs / "ACCEPTANCE.md").write_text("Acceptance: true\n")
        return AgentResult(status="APPROVED", artifacts=[])

    with monkeypatch.context() as patch:
        patch.setattr(specification, "preflight", lambda docs: (None, "old selector error"))
        if legacy:
            def unavailable(docs):
                raise ValueError("unavailable")
            patch.setattr(specification, "contract_sha256", unavailable)
        async with open_checkpointer(temp_config) as cp:
            graph = build_graph(temp_config, runner=runner, checkpointer=cp)
            failed = await graph.ainvoke(new_state("demo", "build", specs=True, provider="claude",
                                                   agent_providers={"reviewer": "codex"}), THREAD)
    assert failed["phase"] == "escalated" and failed["spec_hash"] is None
    assert "acceptance" not in calls
    if legacy:
        path = docs / "specs" / "test_behavior.py"
        path.write_text("def test_behavior():\n    assert 1 == 2\n")
        original[path] = path.read_bytes()
    async with open_checkpointer(temp_config) as cp:
        graph = build_graph(temp_config, runner=runner, checkpointer=cp)
        snapshot = await graph.aget_state(THREAD)
        result = await retry_spec_preflight(graph, snapshot, docs)
        paused = await graph.aget_state(THREAD)
        assert "__interrupt__" in result and paused.next == ("approval",)
        assert paused.values["spec_hash"] and paused.values["spec_error"] is None
        assert paused.values["provider"] == "claude"
        assert paused.values["agent_providers"] == {"reviewer": "codex"}
        assert not paused.values.get("approved") and not paused.values.get("validation")
        assert not paused.values.get("acceptance")
        assert calls.count("specification") == calls.count("acceptance") == 1
        assert "developer" not in calls
        assert all(path.read_bytes() == data for path, data in original.items())
        with pytest.raises(ValueError):
            await retry_spec_preflight(graph, paused, docs)
        await graph.ainvoke(Command(resume="cancel"), THREAD)
        with pytest.raises(ValueError):
            await retry_spec_preflight(graph, await graph.aget_state(THREAD), docs)


@pytest.mark.asyncio
async def test_retry_rejects_changed_contract_and_author_failure(temp_config, monkeypatch):
    from runtime.nodes import specification

    docs = write_contract(temp_config)

    async def runner(node, prompt, config):
        return AgentResult(status="NEEDS_FIX" if node == "specification" else "APPROVED", artifacts=[])

    async with open_checkpointer(temp_config) as cp:
        graph = build_graph(temp_config, runner=runner, checkpointer=cp)
        await graph.ainvoke(new_state("demo", "build", specs=True), THREAD)
        with pytest.raises(ValueError, match="author failed"):
            await retry_spec_preflight(graph, await graph.aget_state(THREAD), docs)

    thread = {"configurable": {"thread_id": "other"}}
    async with open_checkpointer(temp_config) as cp:
        async def approved(node, prompt, config):
            return AgentResult(status="APPROVED", artifacts=[])
        graph = build_graph(temp_config, runner=approved, checkpointer=cp)
        with monkeypatch.context() as patch:
            patch.setattr(specification, "preflight", lambda docs: (None, "old selector error"))
            await graph.ainvoke(new_state("demo", "build", specs=True), thread)
        (docs / "specs" / "test_behavior.py").write_text("def test_behavior():\n    assert True\n")
        with pytest.raises(ValueError, match="changed"):
            await retry_spec_preflight(graph, await graph.aget_state(thread), docs)


@pytest.mark.asyncio
async def test_retry_rejects_implementation_history_even_with_forged_current_state(temp_config):
    docs = write_contract(temp_config)

    async def runner(node, prompt, config):
        if node == "acceptance":
            (docs / "ACCEPTANCE.md").write_text("Acceptance: false\n")
        return AgentResult(status="APPROVED", artifacts=[])

    async with open_checkpointer(temp_config) as cp:
        graph = build_graph(temp_config, runner=runner, checkpointer=cp)
        await graph.ainvoke(new_state("demo", "build", specs=True), THREAD)
        # A failing spec stops validation before the held-out gate.
        result = await graph.ainvoke(Command(resume="approve"), THREAD)
        assert result["phase"] == "escalated"
        await graph.aupdate_state(THREAD, {"approved": False, "spec_hash": None,
                                         "spec_error": "old selector error", "iteration": 0},
                                 as_node="escalate")
        with pytest.raises(ValueError, match="already reached"):
            await retry_spec_preflight(graph, await graph.aget_state(THREAD), docs)


@pytest.mark.asyncio
async def test_retry_hash_mismatch_still_escalates(temp_config, monkeypatch):
    from runtime.nodes import specification

    docs = write_contract(temp_config)
    calls = []

    async def runner(node, prompt, config):
        calls.append(node)
        return AgentResult(status="APPROVED", artifacts=[])

    async with open_checkpointer(temp_config) as cp:
        graph = build_graph(temp_config, runner=runner, checkpointer=cp)
        with monkeypatch.context() as patch:
            patch.setattr(specification, "preflight", lambda docs: (None, "old selector error"))
            await graph.ainvoke(new_state("demo", "build", specs=True), THREAD)
        monkeypatch.setattr(specification, "preflight", lambda docs: ("different", None))
        result = await retry_spec_preflight(graph, await graph.aget_state(THREAD), docs)
        assert result["phase"] == "escalated" and result["spec_hash"] is None
        assert "changed during retry" in result["spec_error"]
        assert "acceptance" not in calls and "developer" not in calls


def test_cli_retry_restores_saved_provider_and_waits_for_approval(temp_config, monkeypatch, capsys):
    import asyncio

    from runtime import cli
    from runtime.nodes import specification

    docs = write_contract(temp_config)
    calls = []

    async def runner(node, prompt, config):
        calls.append((node, config.provider, config.agent_providers))
        return AgentResult(status="APPROVED", artifacts=[])

    async def start():
        async with open_checkpointer(temp_config) as cp:
            graph = build_graph(temp_config, runner=runner, checkpointer=cp)
            with monkeypatch.context() as patch:
                patch.setattr(specification, "preflight", lambda docs: (None, "old selector error"))
                await graph.ainvoke(new_state("demo", "build", specs=True, provider="claude",
                                              agent_providers={"reviewer": "codex"}), THREAD)

    asyncio.run(start())
    monkeypatch.setattr(cli, "load_config", lambda: temp_config)
    monkeypatch.setattr(cli.shutil, "which", lambda binary: binary)
    monkeypatch.setattr(cli, "build_graph", lambda config, checkpointer: build_graph(
        config, runner=runner, checkpointer=checkpointer,
    ))
    assert cli.main(["demo", "--retry-spec-preflight", "--provider", "codex"]) == 2
    assert cli.main(["demo", "--retry-spec-preflight"]) == 0
    assert "APPROVAL REQUIRED" in capsys.readouterr().out
    assert calls[-1] == ("acceptance", "claude", {"reviewer": "codex"})
    assert all(node != "developer" for node, _, _ in calls)


def test_resume_after_retry_checkpoint_requires_approval(temp_config, monkeypatch):
    import asyncio

    from runtime import cli
    from runtime.nodes import specification

    docs = write_contract(temp_config)
    calls = []

    async def runner(node, prompt, config):
        calls.append(node)
        if node == "acceptance":
            (docs / "ACCEPTANCE.md").write_text("Acceptance: true\n")
        return AgentResult(status="APPROVED", artifacts=[])

    async def crash():
        async with open_checkpointer(temp_config) as cp:
            graph = build_graph(temp_config, runner=runner, checkpointer=cp)
            with monkeypatch.context() as patch:
                patch.setattr(specification, "preflight", lambda docs: (None, "old selector error"))
                await graph.ainvoke(new_state("demo", "build", specs=True), THREAD)
            snapshot = await graph.aget_state(THREAD)

            class InterruptedGraph:
                aget_state_history = graph.aget_state_history
                aupdate_state = graph.aupdate_state

                async def ainvoke(self, *args):
                    raise RuntimeError("crash")

            with pytest.raises(RuntimeError, match="crash"):
                await retry_spec_preflight(InterruptedGraph(), snapshot, docs)
            assert (await graph.aget_state(THREAD)).next == ("spec_preflight",)

    asyncio.run(crash())
    monkeypatch.setattr(cli, "load_config", lambda: temp_config)
    monkeypatch.setattr(cli.shutil, "which", lambda binary: binary)
    monkeypatch.setattr(cli, "build_graph", lambda config, checkpointer: build_graph(
        config, runner=runner, checkpointer=checkpointer,
    ))
    assert cli.main(["demo", "--resume"]) == 0
    assert calls.count("acceptance") == 1
    assert "developer" not in calls


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["done", "cancelled"])
async def test_terminal_state_cannot_retry(temp_config, phase):
    from types import SimpleNamespace

    snapshot = SimpleNamespace(next=(), values={
        "phase": phase, "specs": True, "spec_error": "failure",
    })
    with pytest.raises(ValueError, match="not eligible"):
        await retry_spec_preflight(None, snapshot, temp_config.docs_for("demo"))


@pytest.mark.asyncio
async def test_server_rejects_terminal_retry(temp_config, monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace

    HTTPException = pytest.importorskip("fastapi").HTTPException
    from runtime import server

    snapshot = SimpleNamespace(values={"phase": "done", "specs": True, "spec_error": "failure"},
                               next=())

    async def saved_graph(issue):
        return None, snapshot

    monkeypatch.setattr(server, "_config", temp_config)
    monkeypatch.setattr(server, "issue_lock", lambda *args: nullcontext())
    monkeypatch.setattr(server, "_graph_for_saved", saved_graph)
    monkeypatch.setattr(server, "saved_checkout", lambda config, state: config)
    with pytest.raises(HTTPException) as exc:
        await server.retry_preflight("demo")
    assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_author_retry_obeys_new_verdict_and_preflight(temp_config):
    docs = write_contract(temp_config)
    calls = []
    statuses = iter(["NEEDS_FIX", "NEEDS_FIX", "APPROVED"])

    async def runner(node, prompt, config):
        calls.append((node, config.provider, config.agent_providers))
        if node == "specification":
            assert "pending host validation" in prompt
            assert "meaningful assertions" in prompt
            status = next(statuses)
            if status == "APPROVED":
                (docs / "SPECIFICATIONS.md").write_text("invalid")
            return AgentResult(status=status, issues=["missing assertion"] if status == "NEEDS_FIX" else [])
        if node == "acceptance":
            (docs / "ACCEPTANCE.md").write_text("Acceptance: true\n")
        return AgentResult(status="APPROVED")

    async with open_checkpointer(temp_config) as cp:
        graph = build_graph(temp_config, runner=runner, checkpointer=cp)
        await graph.ainvoke(new_state("demo", "build", specs=True), THREAD)
        snapshot = await graph.aget_state(THREAD)
        assert snapshot.values["spec_status"] == "NEEDS_FIX"
        assert "missing assertion" in (docs / "ESCALATION.md").read_text()
        await retry_spec_author(graph, snapshot)
        snapshot = await graph.aget_state(THREAD)
        assert snapshot.values["spec_status"] == "NEEDS_FIX"
        assert [node for node, _, _ in calls].count("specification") == 2
        await retry_spec_author(graph, snapshot)
        snapshot = await graph.aget_state(THREAD)
        assert snapshot.values["spec_status"] == "APPROVED"
        assert snapshot.values["spec_error"] and not snapshot.next
        assert "acceptance" not in [node for node, _, _ in calls]
        with pytest.raises(ValueError, match="NEEDS_FIX"):
            await retry_spec_author(graph, snapshot)


@pytest.mark.asyncio
async def test_author_retry_crash_resumes_at_real_author(temp_config):
    docs = write_contract(temp_config)
    calls = []

    async def runner(node, prompt, config):
        calls.append(node)
        if node == "specification" and calls.count(node) == 1:
            return AgentResult(status="NEEDS_FIX")
        if node == "acceptance":
            (docs / "ACCEPTANCE.md").write_text("Acceptance: true\n")
        return AgentResult(status="APPROVED")

    async with open_checkpointer(temp_config) as cp:
        graph = build_graph(temp_config, runner=runner, checkpointer=cp)
        await graph.ainvoke(new_state("demo", "build", specs=True), THREAD)

        class InterruptedGraph:
            aget_state_history = graph.aget_state_history
            aupdate_state = graph.aupdate_state

            async def ainvoke(self, *args):
                raise RuntimeError("crash")

        with pytest.raises(RuntimeError, match="crash"):
            await retry_spec_author(InterruptedGraph(), await graph.aget_state(THREAD))
        pending = await graph.aget_state(THREAD)
        assert pending.next == ("specification",)
        with pytest.raises(ValueError):
            await retry_spec_author(graph, pending)
        result = await graph.ainvoke(None, THREAD)
        assert "__interrupt__" in result
        assert calls.count("specification") == 2
        assert calls.count("acceptance") == 1
        assert "developer" not in calls


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", [None, "cancel", "approve"])
async def test_author_retry_rejects_approval_lineage_even_if_forged(temp_config, decision):
    docs = write_contract(temp_config)

    async def runner(node, prompt, config):
        if node == "acceptance":
            (docs / "ACCEPTANCE.md").write_text("Acceptance: true\n")
        return AgentResult(status="APPROVED")

    async with open_checkpointer(temp_config) as cp:
        graph = build_graph(temp_config, runner=runner, checkpointer=cp)
        await graph.ainvoke(new_state("demo", "build", specs=True), THREAD)
        if decision:
            await graph.ainvoke(Command(resume=decision), THREAD)
        await graph.aupdate_state(
            THREAD, {"approved": False, "iteration": 0, "base_sha": None, "validation": {},
                     "acceptance": {}, "spec_hash": None, "spec_error": "specification-agent returned NEEDS_FIX",
                     "spec_status": "NEEDS_FIX"}, as_node="specification",
        )
        await graph.ainvoke(None, THREAD)
        snapshot = await graph.aget_state(THREAD)
        assert snapshot.values["phase"] == "escalated"
        with pytest.raises(ValueError, match="already reached"):
            await retry_spec_author(graph, snapshot)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["validation", "heldout", "done"])
async def test_author_retry_rejects_terminal_lineage(temp_config, outcome):
    docs = write_contract(temp_config)
    if outcome != "validation":
        (docs / "specs" / "test_behavior.py").write_text("def test_behavior():\n    assert True\n")

    async def runner(node, prompt, config):
        if node == "acceptance":
            (docs / "ACCEPTANCE.md").write_text(
                f"Acceptance: {'false' if outcome == 'heldout' else 'true'}\n"
            )
        return AgentResult(status="APPROVED")

    async with open_checkpointer(temp_config) as cp:
        graph = build_graph(temp_config, runner=runner, checkpointer=cp)
        await graph.ainvoke(new_state("demo", "build", specs=True), THREAD)
        result = await graph.ainvoke(Command(resume="approve"), THREAD)
        assert result["phase"] == ("done" if outcome == "done" else "escalated")
        if outcome == "heldout":
            assert result["acceptance"] and not all(r["passed"] for r in result["acceptance"].values())
        await graph.aupdate_state(
            THREAD, {"approved": False, "iteration": 0, "base_sha": None, "validation": {},
                     "acceptance": {}, "spec_hash": None, "spec_error": "specification-agent returned NEEDS_FIX",
                     "spec_status": "NEEDS_FIX"}, as_node="specification",
        )
        await graph.ainvoke(None, THREAD)
        with pytest.raises(ValueError, match="already reached"):
            await retry_spec_author(graph, await graph.aget_state(THREAD))


@pytest.mark.asyncio
async def test_author_retry_rejects_failed_and_preflight_errors(temp_config, monkeypatch):
    from runtime.nodes import specification

    docs = write_contract(temp_config)

    async def failed(node, prompt, config):
        return AgentResult(status="FAILED" if node == "specification" else "APPROVED")

    async with open_checkpointer(temp_config) as cp:
        graph = build_graph(temp_config, runner=failed, checkpointer=cp)
        await graph.ainvoke(new_state("demo", "build", specs=True), THREAD)
        with pytest.raises(ValueError, match="NEEDS_FIX"):
            await retry_spec_author(graph, await graph.aget_state(THREAD))

    async def approved(node, prompt, config):
        return AgentResult(status="APPROVED")

    thread = {"configurable": {"thread_id": "preflight"}}
    async with open_checkpointer(temp_config) as cp:
        graph = build_graph(temp_config, runner=approved, checkpointer=cp)
        monkeypatch.setattr(specification, "preflight", lambda docs: (None, "invalid contract"))
        await graph.ainvoke(new_state("demo", "build", specs=True), thread)
        with pytest.raises(ValueError, match="NEEDS_FIX"):
            await retry_spec_author(graph, await graph.aget_state(thread))


def test_cli_author_retry_preserves_provider(temp_config, monkeypatch, capsys):
    import asyncio

    from runtime import cli

    docs = write_contract(temp_config)
    calls = []

    async def runner(node, prompt, config):
        calls.append((node, config.provider, config.agent_providers))
        if node == "specification" and sum(n == node for n, _, _ in calls) == 1:
            return AgentResult(status="NEEDS_FIX")
        if node == "acceptance":
            (docs / "ACCEPTANCE.md").write_text("Acceptance: true\n")
        return AgentResult(status="APPROVED")

    async def start():
        async with open_checkpointer(temp_config) as cp:
            graph = build_graph(temp_config, runner=runner, checkpointer=cp)
            initial = new_state("demo", "build", specs=True, provider="claude",
                                agent_providers={"specification": "codex"})
            initial["worktree"] = str(temp_config.repo_root)
            await graph.ainvoke(initial, THREAD)

    asyncio.run(start())
    monkeypatch.setattr(cli, "load_config", lambda: temp_config)
    monkeypatch.setattr(cli.shutil, "which", lambda binary: binary)
    checkouts = []

    def saved_checkout(config, state, *, require):
        checkouts.append((state["worktree"], require))
        return config

    monkeypatch.setattr(cli, "saved_checkout", saved_checkout)
    monkeypatch.setattr(cli, "build_graph", lambda config, checkpointer: build_graph(
        config, runner=runner, checkpointer=checkpointer,
    ))
    assert cli.main(["demo", "--retry-spec-author", "--provider", "codex"]) == 2
    assert cli.main(["demo", "--retry-spec-author"]) == 0
    assert checkouts == [(str(temp_config.repo_root), True)]
    assert "APPROVAL REQUIRED" in capsys.readouterr().out
    assert calls[-2:] == [
        ("specification", "claude", {"specification": "codex"}),
        ("acceptance", "claude", {"specification": "codex"}),
    ]


@pytest.mark.asyncio
async def test_http_author_retry_preserves_provider(temp_config, monkeypatch):
    HTTPException = pytest.importorskip("fastapi").HTTPException
    from runtime import server

    docs = write_contract(temp_config)
    calls = []

    async def runner(node, prompt, config):
        calls.append((node, config.provider, config.agent_providers))
        if node == "specification" and sum(n == node for n, _, _ in calls) == 1:
            return AgentResult(status="NEEDS_FIX")
        if node == "acceptance":
            (docs / "ACCEPTANCE.md").write_text("Acceptance: true\n")
        return AgentResult(status="APPROVED")

    async with open_checkpointer(temp_config) as cp:
        graph = build_graph(temp_config, runner=runner, checkpointer=cp)
        initial = new_state("demo", "build", specs=True, provider="claude",
                            agent_providers={"specification": "codex"})
        initial["worktree"] = str(temp_config.repo_root)
        await graph.ainvoke(initial, THREAD)
        monkeypatch.setattr(server, "_config", temp_config)
        monkeypatch.setattr(server, "_state", {"checkpointer": cp})
        checkouts = []

        def saved_checkout(config, state, *, require=True):
            checkouts.append((state["worktree"], require))
            return config

        monkeypatch.setattr(server, "saved_checkout", saved_checkout)
        monkeypatch.setattr(server, "build_graph", lambda config, checkpointer: build_graph(
            config, runner=runner, checkpointer=checkpointer,
        ))
        result = await server.retry_author("demo")
        assert result["status"] == "awaiting_approval"
        assert checkouts == [(str(temp_config.repo_root), True), (str(temp_config.repo_root), True)]
        assert calls[-2:] == [
            ("specification", "claude", {"specification": "codex"}),
            ("acceptance", "claude", {"specification": "codex"}),
        ]
        with pytest.raises(HTTPException) as exc:
            await server.retry_author("demo")
        assert exc.value.status_code == 409
