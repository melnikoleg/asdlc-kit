"""End-to-end graph topology with a mock runner (no real LLM calls).

Verifies the determinism guarantees the LangGraph layer exists to provide:
the approval interrupt physically blocks, the fix-loop is hard-capped, the
reviewer re-checks every fix, and terminal states are reached deterministically.
"""

from __future__ import annotations

import sys
import uuid

import pytest
from langgraph.types import Command

from runtime.checkpoint import open_checkpointer
from runtime.claude_runner import AgentResult
from runtime.graph import build_graph
from runtime.state import REVIEW_AGENTS, new_state, review_agents

ISSUE = "demo"


def mock_runner(review_fail_times=0, fan_out=2):
    """Runner that fails the whole review fan-out ``review_fail_times`` times."""
    counters = {"calls_in_round": 0}

    async def runner(node, prompt, config):
        if node in REVIEW_AGENTS:
            counters["calls_in_round"] += 1
            round_index = (counters["calls_in_round"] - 1) // fan_out
            if round_index < review_fail_times:
                return AgentResult(status="NEEDS_FIX", artifacts=[f"docs/{ISSUE}/{node}.md"])
        return AgentResult(status="APPROVED", artifacts=[f"docs/{ISSUE}/{node}.md"])

    return runner


def write_plan(config, cmd):
    docs = config.docs_for(ISSUE)
    docs.mkdir(parents=True, exist_ok=True)
    (docs / "PLAN.md").write_text("## Phase 1\n" + (f"Validation: {cmd}\n" if cmd else ""))


def write_strategy(config, fields: dict):
    docs = config.docs_for(ISSUE)
    docs.mkdir(parents=True, exist_ok=True)
    with (docs / "PLAN.md").open("a") as plan:
        plan.writelines(f"{key}: {value}\n" for key, value in fields.items())


def server_strategy(e2e):
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    return {
        "Layers": "api-e2e",
        "Start": f"{sys.executable} -m http.server {port} --bind 127.0.0.1",
        "Healthcheck": f"http://127.0.0.1:{port}/",
        "E2E": e2e.format(port=port),
    }


def write_acceptance(config, cmd):
    docs = config.docs_for(ISSUE)
    docs.mkdir(parents=True, exist_ok=True)
    (docs / "ACCEPTANCE.md").write_text(f"AC-1\nAcceptance: {cmd}\n")


async def drive(
    config, *, review_fail_times=0, plan_cmd="true", approve=True, acceptance_cmd="true",
    devops=False, strategy=None, runner=None,
):
    write_plan(config, plan_cmd)
    if strategy is not None:
        write_strategy(config, strategy)
    if acceptance_cmd is not None:
        write_acceptance(config, acceptance_cmd)
    thread = {"configurable": {"thread_id": f"{ISSUE}-{uuid.uuid4()}"}}
    async with open_checkpointer(config) as cp:
        graph = build_graph(
            config,
            runner=runner or mock_runner(review_fail_times, fan_out=3 if devops else 2),
            checkpointer=cp,
        )
        first = await graph.ainvoke(new_state(ISSUE, "build a thing", devops=devops), thread)
        snap = await graph.aget_state(thread)
        paused_at_approval = snap.next == ("approval",)
        dev_ran_early = "developer" in snap.values.get("verdicts", {})
        final = await graph.ainvoke(
            Command(resume="approve" if approve else "cancel"), thread
        )
    return {
        "first": first,
        "paused_at_approval": paused_at_approval,
        "dev_ran_early": dev_ran_early,
        "final": final,
    }


@pytest.mark.asyncio
async def test_interrupt_blocks_before_developer(temp_config):
    out = await drive(temp_config)
    assert out["paused_at_approval"] is True
    assert "__interrupt__" in out["first"]
    assert out["dev_ran_early"] is False  # developer did NOT run before approval


@pytest.mark.parametrize("provider", ["codex", "claude"])
def test_cli_status_and_resume_preserve_approval_and_provider(
    temp_config, monkeypatch, capsys, provider,
):
    from runtime import cli

    write_plan(temp_config, "true")
    e2e = {"E2E": "touch e2e-ran"}
    if provider == "codex":
        write_strategy(temp_config, e2e)
    else:
        (temp_config.docs_for(ISSUE) / "TEST_STRATEGY.md").write_text("E2E: touch e2e-ran\n")
    write_acceptance(temp_config, "true")
    calls = []
    interrupted = False

    async def runner(node, prompt, config):
        nonlocal interrupted
        calls.append((node, config.provider))
        if node == "developer" and not interrupted:
            interrupted = True
            raise RuntimeError("lost connection")
        return AgentResult(status="APPROVED", artifacts=[])

    monkeypatch.setattr(cli, "build_graph", lambda config, checkpointer: build_graph(
        config, runner=runner, checkpointer=checkpointer,
    ))
    monkeypatch.setattr(cli.shutil, "which", lambda binary: binary)

    assert cli.main([ISSUE, "Export orders", "--provider", provider, "--no-specs"]) == 0
    assert "APPROVAL REQUIRED" in capsys.readouterr().out
    assert cli.main([ISSUE, "--resume"]) == 0
    status = capsys.readouterr().out
    assert "awaiting_approval" in status and "--approve" in status
    assert all(node != "developer" for node, _ in calls)
    assert cli.main([ISSUE, "Duplicate export"]) == 2

    monkeypatch.setenv("ASDLC_PROVIDER", "claude" if provider == "codex" else "codex")
    assert cli.main([ISSUE, "--approve"]) == 1
    assert "lost connection" in capsys.readouterr().err
    monkeypatch.setattr(cli.shutil, "which", lambda binary: None)
    assert cli.main([ISSUE, "--status"]) == 0
    status = capsys.readouterr().out
    assert "Pending stage: developer" in status and f"provider: {provider}" in status

    monkeypatch.setattr(cli.shutil, "which", lambda binary: binary)
    assert cli.main([ISSUE, "--approve"]) == 2
    assert cli.main([ISSUE, "--resume"]) == 0
    assert "phase=done" in capsys.readouterr().out
    assert all(actual == provider for _, actual in calls)
    assert (temp_config.repo_root / "e2e-ran").is_file()


@pytest.mark.asyncio
async def test_specs_mode_accepts_approved_executable_contract(temp_config):
    docs = temp_config.docs_for(ISSUE)
    (docs / "specs").mkdir(parents=True, exist_ok=True)
    (docs / "PRD.md").write_text("## Acceptance Criteria\nAC-1: behaves correctly\n")
    (docs / "specs" / "check.py").write_text("assert True\n")
    (docs / "SPECIFICATIONS.md").write_text(
        "## AC-1 — behavior\nGiven: existing state\nWhen: command sent\n"
        "Then: expected result\nSpec: python docs/demo/specs/check.py\n"
    )
    write_plan(temp_config, "true")
    write_acceptance(temp_config, "true")
    thread = {"configurable": {"thread_id": f"{ISSUE}-{uuid.uuid4()}"}}
    async with open_checkpointer(temp_config) as cp:
        graph = build_graph(temp_config, runner=mock_runner(), checkpointer=cp)
        await graph.ainvoke(new_state(ISSUE, "build a thing", specs=True), thread)
        snap = await graph.aget_state(thread)
        assert snap.next == ("approval",)
        final = await graph.ainvoke(Command(resume="approve"), thread)
    assert final["phase"] == "done"
    assert final["spec_hash"]
    assert any(key.startswith("Spec AC-1") for key in final["validation"])


@pytest.mark.asyncio
async def test_specs_preflight_blocks_missing_contract(temp_config):
    write_plan(temp_config, "true")
    write_acceptance(temp_config, "true")
    thread = {"configurable": {"thread_id": f"{ISSUE}-{uuid.uuid4()}"}}
    async with open_checkpointer(temp_config) as cp:
        graph = build_graph(temp_config, runner=mock_runner(), checkpointer=cp)
        final = await graph.ainvoke(new_state(ISSUE, "build a thing", specs=True), thread)
    assert final["phase"] == "escalated"
    assert final["spec_error"]


@pytest.mark.asyncio
async def test_happy_path_reaches_done(temp_config):
    out = await drive(temp_config)
    final = out["final"]
    assert final["phase"] == "done"
    assert final["iteration"] == 0
    assert all(final["verdicts"][a] == "APPROVED" for a in review_agents(final))
    assert "devops" not in final["verdicts"]


@pytest.mark.asyncio
async def test_validation_failure_caps_at_escalation(temp_config):
    out = await drive(temp_config, plan_cmd="false")
    final = out["final"]
    assert final["phase"] == "escalated"
    assert final["iteration"] == temp_config.max_iterations + 1


@pytest.mark.asyncio
async def test_review_failure_then_recovery(temp_config):
    out = await drive(temp_config, review_fail_times=2)
    final = out["final"]
    assert final["phase"] == "done"
    assert final["iteration"] == 2


@pytest.mark.asyncio
async def test_review_failure_exhausts_budget(temp_config):
    out = await drive(temp_config, review_fail_times=99)
    final = out["final"]
    assert final["phase"] == "escalated"
    assert set(final["failing_agents"]) == {"reviewer", "qa"}


@pytest.mark.asyncio
async def test_cancel_at_gate_escalates_without_developer(temp_config):
    out = await drive(temp_config, approve=False)
    final = out["final"]
    assert final["phase"] == "escalated"
    assert "developer" not in final.get("verdicts", {})


@pytest.mark.asyncio
async def test_heldout_pass_reaches_done(temp_config):
    out = await drive(temp_config, acceptance_cmd="true")
    final = out["final"]
    assert final["phase"] == "done"
    assert all(r["passed"] for r in final["acceptance"].values())


@pytest.mark.asyncio
async def test_heldout_failure_escalates_without_fix_loop(temp_config):
    # Review passes, but the held-out suite fails → escalate. The developer is
    # never re-run against it (iteration stays at 0), so the gate stays held-out.
    out = await drive(temp_config, acceptance_cmd="false")
    final = out["final"]
    assert final["phase"] == "escalated"
    assert final["iteration"] == 0
    assert any(not r["passed"] for r in final["acceptance"].values())


@pytest.mark.asyncio
async def test_developer_prompt_never_shows_acceptance(temp_config):
    seen_prompts = []

    async def spy_runner(node, prompt, config):
        if node == "developer":
            seen_prompts.append(prompt)
        return AgentResult(status="APPROVED", artifacts=[f"docs/{ISSUE}/{node}.md"])

    write_plan(temp_config, "true")
    write_acceptance(temp_config, "true")
    thread = {"configurable": {"thread_id": f"{ISSUE}-{uuid.uuid4()}"}}
    async with open_checkpointer(temp_config) as cp:
        graph = build_graph(temp_config, runner=spy_runner, checkpointer=cp)
        await graph.ainvoke(new_state(ISSUE, "build a thing"), thread)
        await graph.ainvoke(Command(resume="approve"), thread)

    assert seen_prompts, "developer node never ran"
    for prompt in seen_prompts:
        assert "ACCEPTANCE.md" in prompt  # the blindness instruction is present
        assert "NOT read" in prompt


@pytest.mark.asyncio
async def test_state_json_is_mirrored(temp_config):
    await drive(temp_config)
    state_file = temp_config.docs_for(ISSUE) / "STATE.json"
    assert state_file.is_file()
    import json

    data = json.loads(state_file.read_text())
    assert data["issue"] == ISSUE
    assert data["phase"] == "done"


@pytest.mark.asyncio
async def test_metrics_recorded_for_every_agent(temp_config):
    out = await drive(temp_config)
    final = out["final"]
    # One metric per agent run. devops is opt-in.
    agents = {m["agent"] for m in final["metrics"]}
    assert agents == {
        "product-agent", "planner-agent", "acceptance-agent",
        "developer-agent", "reviewer-agent", "qa-agent",
    }
    # And the full list is mirrored to METRICS.json.
    import json

    metrics_file = temp_config.docs_for(ISSUE) / "METRICS.json"
    assert metrics_file.is_file()
    disk = json.loads(metrics_file.read_text())
    assert len(disk) == len(final["metrics"])


@pytest.mark.asyncio
async def test_devops_runs_only_when_opted_in(temp_config):
    out = await drive(temp_config, devops=True)
    assert out["final"]["phase"] == "done"
    assert out["final"]["verdicts"]["devops"] == "APPROVED"


@pytest.mark.asyncio
async def test_e2e_failure_loops_to_developer_then_escalates(temp_config):
    strategy = server_strategy("curl -sf http://127.0.0.1:{port}/missing-page -o /dev/null")
    out = await drive(temp_config, strategy=strategy)
    final = out["final"]
    assert final["phase"] == "escalated"
    assert final["iteration"] == temp_config.max_iterations + 1
    assert any("missing-page" in cmd and not r["passed"] for cmd, r in final["validation"].items())


@pytest.mark.asyncio
async def test_e2e_and_heldout_run_against_booted_app(temp_config):
    strategy = server_strategy("curl -sf http://127.0.0.1:{port}/ -o /dev/null")
    acc = strategy["Healthcheck"]
    out = await drive(temp_config, strategy=strategy, acceptance_cmd=f"curl -sf {acc} -o /dev/null")
    final = out["final"]
    assert final["phase"] == "done"
    assert all(r["passed"] for r in final["validation"].values())
    assert all(r["passed"] for r in final["acceptance"].values())


@pytest.mark.asyncio
@pytest.mark.parametrize("qa_breaks_e2e", [False, True])
async def test_host_e2e_handoff_and_retest(temp_config, qa_breaks_e2e):
    prompts = {}
    root = temp_config.repo_root
    ready = root / "ready"
    checked = root / "e2e-checked"
    accepted = root / "accepted"

    async def spy(node, prompt, config):
        prompts.setdefault(node, prompt)
        if node == "developer":
            assert "pending host validation" in prompt
            assert "asdlc-e2e" not in prompt
            if "FIX MODE" not in prompt:
                ready.touch()
        if node == "qa":
            assert checked.is_file()
            assert "pending host validation" in prompt
            assert "asdlc-e2e" not in prompt
            if qa_breaks_e2e:
                ready.unlink()
        return AgentResult(status="APPROVED")

    outcome = await drive(
        temp_config, runner=spy,
        strategy={"Type": "cli", "E2E": "test -f ready && touch e2e-checked"},
        acceptance_cmd="touch accepted",
    )
    for node in ("developer", "qa", "acceptance", "planner"):
        assert "PLAN.md" in prompts[node], node
    final = outcome["final"]
    assert final["validation"]["E2E: test -f ready && touch e2e-checked"]["passed"] is not qa_breaks_e2e
    assert final["phase"] == ("escalated" if qa_breaks_e2e else "done")
    assert accepted.is_file() is not qa_breaks_e2e


@pytest.mark.asyncio
async def test_fix_prompt_includes_failed_command_output(temp_config):
    dev_prompts = []

    async def spy(node, prompt, config):
        if node == "developer":
            dev_prompts.append(prompt)
        return AgentResult(status="APPROVED")

    await drive(temp_config, runner=spy, plan_cmd="echo marker-xyz; false")
    fix = [p for p in dev_prompts if "FIX MODE" in p]
    assert fix and all("marker-xyz" in p for p in fix)
    assert all("REVIEW.md" not in p for p in fix)  # nothing to read yet


@pytest.mark.asyncio
async def test_plan_losing_checks_after_approval_escalates_not_loops(temp_config):
    write_plan(temp_config, "true")
    write_acceptance(temp_config, "true")
    thread = {"configurable": {"thread_id": str(uuid.uuid4())}}
    async with open_checkpointer(temp_config) as cp:
        graph = build_graph(temp_config, runner=mock_runner(), checkpointer=cp)
        await graph.ainvoke(new_state(ISSUE, "build a thing"), thread)
        (temp_config.docs_for(ISSUE) / "PLAN.md").write_text("no checks\n")
        final = await graph.ainvoke(Command(resume="approve"), thread)
    assert final["phase"] == "escalated"
    assert final["iteration"] == 1  # no fix loop burned on something the developer can't fix
    assert final["failing_agents"] == ["planner"]
    assert "MISCONFIGURED" in final["validation"]
    escalation = (temp_config.docs_for(ISSUE) / "ESCALATION.md").read_text()
    assert "misconfigured" in escalation and "Validation:" in escalation


@pytest.mark.asyncio
async def test_missing_acceptance_suite_escalates(temp_config):
    write_plan(temp_config, "true")
    final = await plan_only(temp_config, mock_runner())
    assert final["phase"] == "escalated"
    assert "ACCEPTANCE.md" in final["planning_error"]


async def plan_only(config, runner, specs=False):
    async with open_checkpointer(config) as cp:
        graph = build_graph(config, runner=runner, checkpointer=cp)
        return await graph.ainvoke(
            new_state(ISSUE, "build a thing", specs=specs),
            {"configurable": {"thread_id": str(uuid.uuid4())}},
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", ["product", "planner", "acceptance"])
async def test_failed_planning_agent_stops_before_approval(temp_config, failing):
    write_plan(temp_config, "true")
    write_acceptance(temp_config, "true")
    seen = []

    async def runner(node, prompt, config):
        seen.append(node)
        return AgentResult(status="FAILED" if node == failing else "APPROVED", issues=["marker-why"])

    final = await plan_only(temp_config, runner)
    assert final["phase"] == "escalated" and "__interrupt__" not in final
    assert seen[-1] == failing
    escalation = (temp_config.docs_for(ISSUE) / "ESCALATION.md").read_text()
    assert f"Planning failed: {failing}-agent returned FAILED: marker-why" in escalation


@pytest.mark.asyncio
async def test_reviewer_rechecks_code_changed_for_qa(temp_config):
    runs = {"reviewer": 0, "qa": 0}

    async def runner(node, prompt, config):
        if node in runs:
            runs[node] += 1
        return AgentResult(status="NEEDS_FIX" if node == "qa" and runs["qa"] == 1 else "APPROVED")

    out = await drive(temp_config, runner=runner)
    assert out["final"]["phase"] == "done"
    assert runs == {"reviewer": 2, "qa": 2}


def write_specs(config, body):
    docs = config.docs_for(ISSUE)
    (docs / "specs").mkdir(parents=True, exist_ok=True)
    (docs / "PRD.md").write_text("AC-1: behaves\n")
    (docs / "specs" / "check.py").write_text(body)
    (docs / "SPECIFICATIONS.md").write_text(
        "## AC-1\nGiven: a\nWhen: b\nThen: c\n"
        f"Spec: {sys.executable} docs/demo/specs/check.py\n"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("body, expected", [("pass\n", "green"), ("assert False\n", "red (exit 1)")])
async def test_approval_shows_spec_results_before_implementation(temp_config, body, expected):
    write_specs(temp_config, body)
    write_plan(temp_config, "true")
    write_acceptance(temp_config, "true")
    paused = await plan_only(temp_config, mock_runner(), specs=True)
    payload = paused["__interrupt__"][0].value
    assert list(payload["spec_baseline"].values()) == [expected]


def test_cli_summarizes_approval_and_result(temp_config, monkeypatch, capsys):
    from runtime import cli

    write_specs(temp_config, "pass\n")
    docs = temp_config.docs_for(ISSUE)
    (docs / "PRD.md").write_text("AC-1: behaves\nAC-2: fails first\n")
    (docs / "specs" / "red.py").write_text(
        "import pathlib\nassert pathlib.Path('built').exists()\n")
    contract = (docs / "SPECIFICATIONS.md").read_text()
    (docs / "SPECIFICATIONS.md").write_text(
        "## AC-2\nGiven: a\nWhen: b\nThen: built\n"
        f"Spec: {sys.executable} docs/demo/specs/red.py\n{contract}")
    write_plan(temp_config, "true")
    write_acceptance(temp_config, "true")

    async def runner(node, prompt, config):
        if node == "developer":
            (config.repo_root / "built").touch()
        return AgentResult(status="APPROVED")

    monkeypatch.setattr(cli.shutil, "which", lambda binary: binary)
    monkeypatch.setattr(cli, "build_graph", lambda config, checkpointer: build_graph(
        config, runner=runner, checkpointer=checkpointer,
    ))
    assert cli.main([ISSUE, "Export orders"]) == 0  # specs are on by default
    started = capsys.readouterr().out
    assert cli.main([ISSUE, "--status"]) == 0
    for out in (started, capsys.readouterr().out):
        assert "• AC-2: built [red (exit 1)]" in out
        assert out.index("⚠ AC-1: c [green]") < out.index("• AC-2")
    assert cli.main([ISSUE, "--approve"]) == 0
    assert "Held-out acceptance: 1/1 passed" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_app_crash_before_specs_goes_to_developer(temp_config):
    write_specs(temp_config, "pass\n")
    write_plan(temp_config, "true")
    strategy = server_strategy("true")
    strategy["Start"] = f"test -f fixed && exec {strategy['Start']}"
    write_strategy(temp_config, strategy)
    write_acceptance(temp_config, "true")
    prompts = []

    async def runner(node, prompt, config):
        if node == "developer":
            prompts.append(prompt)
            if len(prompts) == 2:
                (config.repo_root / "fixed").touch()
        return AgentResult(status="APPROVED")

    thread = {"configurable": {"thread_id": str(uuid.uuid4())}}
    async with open_checkpointer(temp_config) as cp:
        graph = build_graph(temp_config, runner=runner, checkpointer=cp)
        paused = await graph.ainvoke(new_state(ISSUE, "build a thing", specs=True), thread)
        baseline = paused["__interrupt__"][0].value["spec_baseline"]
        assert list(baseline.values()) == ["green"]  # empty test, flagged even though the app cannot start
        final = await graph.ainvoke(Command(resume="approve"), thread)
    assert final["phase"] == "done" and final["iteration"] == 1
    assert "app exited early" in prompts[1]


@pytest.mark.asyncio
async def test_reviewer_sees_diff_and_validation_not_implementation(temp_config):
    prompts = {}

    async def spy(node, prompt, config):
        prompts.setdefault(node, prompt)
        return AgentResult(status="APPROVED")

    await drive(temp_config, runner=spy)
    review = prompts["reviewer"]
    assert "Decisions in docs/demo/PLAN.md" in review
    assert "Do NOT read docs/demo/IMPLEMENTATION.md" in review
    assert review.count("IMPLEMENTATION.md") == 1  # only the prohibition mentions it
    assert "git diff" in review
    assert "`true` → PASS" in review


@pytest.mark.asyncio
async def test_base_sha_recorded_from_git_head(temp_config):
    import subprocess

    root = temp_config.repo_root
    subprocess.run(["git", "-C", str(root), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(root), "-c", "user.email=t@t", "-c", "user.name=t",
                    "commit", "-q", "--allow-empty", "-m", "base"], check=True)
    head = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"],
                          capture_output=True, text=True, check=True).stdout.strip()
    prompts = {}

    async def spy(node, prompt, config):
        prompts.setdefault(node, prompt)
        return AgentResult(status="APPROVED", artifacts=[])

    out = await drive(temp_config, runner=spy)
    assert out["final"]["base_sha"] == head
    assert f"git diff {head}" in prompts["reviewer"]


def test_freehand_checkpoint_copies_wait_for_independent_approval(temp_config, monkeypatch, capsys, tmp_path):
    import runpy
    import shutil
    from pathlib import Path
    from runtime import cli

    helper = runpy.run_path(str(Path(__file__).resolve().parents[2] / "docs/freehand/run.py"))
    write_plan(temp_config, "true")
    write_acceptance(temp_config, "true")
    monkeypatch.setattr(cli.shutil, "which", lambda binary: binary)
    monkeypatch.setattr(cli, "build_graph", lambda config, checkpointer: build_graph(
        config, runner=mock_runner(), checkpointer=checkpointer,
    ))
    assert cli.main([ISSUE, "Export orders", "--provider", "codex", "--no-specs"]) == 0
    assert "APPROVAL REQUIRED" in capsys.readouterr().out

    original = temp_config.repo_root
    database = temp_config.sqlite_path
    copies = []
    for name in ("A", "B"):
        copy = tmp_path / name
        shutil.copytree(original, copy, ignore=shutil.ignore_patterns(database.name + "*", "A", "B"))
        copied_database = copy / database.relative_to(original)
        helper["copy_checkpoint"](database, copied_database)
        copies.append((copy, copied_database))

    for index, (copy, copied_database) in enumerate(copies):
        monkeypatch.setenv("ASDLC_REPO_ROOT", str(copy))
        monkeypatch.setenv("ASDLC_SQLITE_PATH", str(copied_database))
        assert cli.main([ISSUE, "--resume"]) == 0
        assert "awaiting_approval" in capsys.readouterr().out
        if index == 0:
            assert cli.main([ISSUE, "--approve"]) == 0
            assert helper["phase"](copy, ISSUE) == "done"
    monkeypatch.setenv("ASDLC_REPO_ROOT", str(original))
    monkeypatch.setenv("ASDLC_SQLITE_PATH", str(database))
    assert cli.main([ISSUE, "--resume"]) == 0
    assert "awaiting_approval" in capsys.readouterr().out


async def test_http_validation_blocks_on_environment_without_retry(temp_config, monkeypatch):
    from runtime.nodes import validate

    monkeypatch.setattr(validate, "http_environment_error", lambda commands: "loopback denied")
    outcome = await drive(temp_config, strategy={"Type": "http-api", "E2E": "true"})
    final = outcome["final"]
    assert final["phase"] == "escalated"
    assert final["iteration"] == 0
    assert final["validation"]["ENVIRONMENT_BLOCKED"]["output"] == "loopback denied"
    assert "qa" not in final["verdicts"]
    assert final["environment_error"] == "loopback denied"
    assert "Test environment blocked" in (temp_config.docs_for(ISSUE) / "ESCALATION.md").read_text()


async def test_http_validation_keeps_stage_evidence_and_rechecks_after_qa(temp_config, monkeypatch):
    from runtime.nodes import validate

    monkeypatch.setattr(validate, "http_environment_error", lambda commands: None)
    calls = []

    async def runner(node, prompt, config):
        if node == "qa":
            assert "validation: true (exit 0)" in prompt
            assert "e2e: true (exit 0)" in prompt
            calls.append("qa")
        return AgentResult(status="APPROVED", artifacts=[])

    original = validate.run_with_app

    def e2e(*args, **kwargs):
        calls.append("e2e")
        return original(*args, **kwargs)

    monkeypatch.setattr(validate, "run_with_app", e2e)
    outcome = await drive(temp_config, runner=runner, strategy={"Type": "http-api", "E2E": "true"})
    final = outcome["final"]
    assert final["phase"] == "done"
    assert calls == ["e2e", "qa", "e2e"]
    assert final["validation"]["true"]["stage"] == "validation"
    assert final["validation"]["E2E: true"]["stage"] == "e2e"


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", ["product", "planner", "acceptance"])
async def test_retry_reruns_only_from_failed_planning_agent(temp_config, failing):
    from runtime.recovery import retry

    write_plan(temp_config, "true")
    write_acceptance(temp_config, "true")
    write_specs(temp_config, "pass\n")
    broken, seen = True, []

    async def runner(node, prompt, config):
        seen.append(node)
        return AgentResult(status="FAILED" if broken and node == failing else "APPROVED")

    thread = {"configurable": {"thread_id": str(uuid.uuid4())}}
    async with open_checkpointer(temp_config) as cp:
        graph = build_graph(temp_config, runner=runner, checkpointer=cp)
        await graph.ainvoke(new_state(ISSUE, "build a thing", specs=True), thread)
        broken = False
        seen.clear()
        docs = temp_config.docs_for(ISSUE)
        paused = await retry(graph, await graph.aget_state(thread), docs, 3)
        stages = ["product", "planner", "specification", "acceptance"]
        assert "__interrupt__" in paused and seen == stages[stages.index(failing):]
        assert paused["requirement"] == "build a thing" and not paused["planning_error"]
        final = await graph.ainvoke(Command(resume="approve"), thread)
        assert final["phase"] == "done" and "qa" not in final["verdicts"]
        with pytest.raises(ValueError, match="nothing to retry"):
            await retry(graph, await graph.aget_state(thread), docs, 3)


@pytest.mark.asyncio
async def test_plan_without_validation_lines_stops_before_approval(temp_config):
    from runtime.recovery import retry

    docs = temp_config.docs_for(ISSUE)
    docs.mkdir(parents=True, exist_ok=True)
    plan = docs / "PLAN.md"
    plan.write_text("### Validation\n```\npytest\n```\nValidation: ```bash\npytest\n```\n")
    write_acceptance(temp_config, "true")
    seen = []

    async def runner(node, prompt, config):
        seen.append(node)
        return AgentResult(status="APPROVED")

    thread = {"configurable": {"thread_id": str(uuid.uuid4())}}
    async with open_checkpointer(temp_config) as cp:
        graph = build_graph(temp_config, runner=runner, checkpointer=cp)
        stopped = await graph.ainvoke(new_state(ISSUE, "build"), thread)
        assert stopped["phase"] == "escalated" and "Validation:" in stopped["planning_error"]
        assert seen == ["product", "planner"]
        plan.write_text("Validation: `true`\n")
        paused = await retry(graph, await graph.aget_state(thread), docs, 3)
        assert "__interrupt__" in paused and seen[2:] == ["planner", "acceptance"]


def test_unquote_keeps_partial_code_spans():
    from runtime.validation import unquote

    assert unquote("`pytest -q`") == "pytest -q"
    assert unquote("file is exactly `a`") == "file is exactly `a`"
    assert unquote("echo `date`") == "echo `date`"
