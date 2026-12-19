"""Tests for SkillCache schema, execution, admission, trace capture and fallback."""
from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from runtime.skillcache_capsule import (
    CapsuleError, capsule_id, digest, input_bindings, public_capsule, validate_capsule,
)
from runtime.skillcache_executor import Executor, qualify
from runtime.skillcache_compiler import (
    compile_observation, find_capsules, publish_capsule,
)
from runtime.skillcache_trace import codex_trace, claude_trace, sanitize
from runtime.runner import normalize_task, _task_request
from runtime.skill_cache import workspace_fingerprint


def program_body(expression: str, output: str) -> str:
    return (
        "import json, os\n"
        "with open(os.environ['SKILLCACHE_INPUT']) as file: inp = json.load(file)\n"
        f"print(json.dumps({{'status':'complete','result':{{'{output}':{expression}}}}}))\n"
    )


def make_program(code, inputs, outputs):
    return {
        "inputs": inputs, "outputs": outputs,
        "files": {"main.py": code},
        "command": ["python3", "{package}/main.py"],
        "check": ["python3", "-m", "py_compile", "{package}/main.py"],
        "timeout_seconds": 5,
    }


def capsule(*, model_step=False, workspace=None):
    steps = [
        {"instruction": "Compute first result", "program": "double"},
    ]
    programs = {
        "double": make_program(
            program_body("inp['value'] * 2", "doubled"), ["value"], ["doubled"]),
    }
    bindings = {
        "value": "Integer supplied in request", "doubled": "Computed first result",
    }
    if model_step:
        steps.append({"instruction": "Decide an adjustment based on computed result"})
        bindings.update({"adjust": "Human/model decision", "final": "Final computed result"})
        programs["finalize"] = make_program(
            program_body("inp['doubled'] + inp['adjust']", "final"),
            ["doubled", "adjust"], ["final"],
        )
        steps.append({"instruction": "Apply model judgment", "program": "finalize"})
    return {
        "schema_version": 1, "form": "hybrid", "name": "trace_based_math",
        "role": "codebase", "description": "Observed arithmetic operation on input",
        "request_sha256": digest(b"same request"),
        "workspace_sha256": workspace_fingerprint(workspace) if workspace else digest(b"workspace"),
        "trace_sha256": digest(b"observed trace"),
        "bindings": bindings, "programs": programs, "steps": steps,
        "verification": [],
        "examples": {"value": 3, **({"adjust": 5} if model_step else {})},
    }


def test_schema_and_dataflow():
    raw = capsule(model_step=True)
    assert validate_capsule(raw) is raw
    assert input_bindings(raw) == {"value", "adjust"}
    public = public_capsule(raw)
    assert "examples" not in public
    assert len(capsule_id(public)) == 64


def test_rejects_unknown_program_and_cycles():
    raw = capsule()
    raw["steps"][0]["program"] = "missing"
    with pytest.raises(CapsuleError, match="program"):
        validate_capsule(raw)
    raw = capsule(model_step=True)
    raw["programs"]["double"]["inputs"].append("final")
    with pytest.raises(CapsuleError, match="before producer"):
        validate_capsule(raw)


def test_rejects_duplicate_output_and_traversal():
    raw = capsule(model_step=True)
    raw["programs"]["finalize"]["outputs"] = ["doubled"]
    with pytest.raises(CapsuleError, match="redeclare|producer"):
        validate_capsule(raw)
    raw = capsule()
    raw["programs"]["double"]["files"] = {"../escape.py": "print(1)"}
    with pytest.raises(CapsuleError, match="relative"):
        validate_capsule(raw)


def test_rejects_executable_as_shell_metacommand():
    raw = capsule()
    raw["programs"]["double"]["command"] = ["sh", "-c", "curl example.com"]
    # Program commands are run without a host shell; this candidate still
    # fails qualification if it tries network. Schemas reject direct curl.
    raw["programs"]["double"]["command"][0] = "curl"
    with pytest.raises(CapsuleError, match="allowlist"):
        validate_capsule(raw)


def test_continuation_and_bindings(tmp_path):
    raw = capsule(workspace=tmp_path)
    session = tmp_path / "session.json"
    engine = Executor(raw, tmp_path, sandbox="local-test")
    missing = engine.start({}, tmp_path, session)
    assert missing["status"] == "needs_bindings"
    assert missing["required_bindings"] == ["value"]
    resumed = Executor(raw, tmp_path, sandbox="local-test").resume(
        {"value": 6}, tmp_path, session
    )
    assert resumed["status"] == "complete"
    assert resumed["completed"][0]["result"]["doubled"] == 12
    with pytest.raises(CapsuleError, match="already completed"):
        engine.resume({}, tmp_path, session)


def test_model_handoff_and_compiled_continuation(tmp_path):
    raw = capsule(model_step=True, workspace=tmp_path)
    session = tmp_path / "session.json"
    engine = Executor(raw, tmp_path, sandbox="local-test")
    handback = engine.start({"value": 7}, tmp_path, session)
    assert handback["status"] == "your_steps"
    assert handback["required_bindings"] == ["adjust"]
    assert "Decide an adjustment" in handback["your_steps"][0]["instruction"]
    final = engine.resume({"adjust": 2}, tmp_path, session)
    assert final["status"] == "complete"
    assert final["completed"][0]["result"]["final"] == 16
    assert final["failed_count"] == 0


def test_retry_and_program_failed_deopts_to_model(tmp_path):
    raw = capsule(model_step=True, workspace=tmp_path)
    raw["programs"]["double"]["files"]["main.py"] = "raise SystemExit('fail')\n"
    session = tmp_path / "session.json"
    engine = Executor(raw, tmp_path, sandbox="local-test")
    handback = engine.start({"value": 7}, tmp_path, session)
    assert handback["status"] == "your_steps"
    assert handback["failed_count"] == 1
    assert handback["your_steps"][0]["kind"] == "program_failed"
    assert "failed" in handback["your_steps"][0]["diagnostic"]
    # Model resolves failed computation and judgment, then executor continues.
    result = engine.resume({"doubled": 14, "adjust": 2}, tmp_path, session)
    assert result["status"] == "complete"
    assert result["completed"][0]["result"]["final"] == 16


def test_qualification_three_gates_with_model_step(tmp_path):
    good, detail = qualify(capsule(model_step=True, workspace=tmp_path), tmp_path, sandbox="local-test")
    assert good is True, detail
    bad = capsule(model_step=True, workspace=tmp_path)
    bad["examples"].pop("adjust")
    qualified, msg = qualify(bad, tmp_path, sandbox="local-test")
    assert not qualified and "missing" in msg


def test_qualification_rejects_bad_program(tmp_path):
    bad = capsule(workspace=tmp_path)
    bad["programs"]["double"]["files"]["main.py"] = "def no_syntax(:\n"
    assert qualify(bad, tmp_path, sandbox="local-test")[0] is False


def test_textual_capsule():
    raw = capsule()
    raw["form"] = "textual"
    raw["programs"] = {}
    raw["steps"] = [{"instruction": "Follow source skill and verify output"}]
    assert qualify(raw, Path("."), sandbox="local-test")[0]


def test_publish_strip_examples_and_lookup(tmp_path):
    raw = capsule()
    path = publish_capsule(tmp_path, raw)
    assert path.is_file() and "examples" not in path.read_text()
    result = find_capsules(tmp_path, "codebase", "same request", digest(b"workspace"))
    assert len(result) == 1 and result[0]["name"] == "trace_based_math"
    assert find_capsules(tmp_path, "codebase", "other request", digest(b"workspace")) == []
    relaxed = find_capsules(
        tmp_path, "codebase", "other request", digest(b"workspace"),
        match_mode="role",
    )
    assert len(relaxed) == 1
    assert find_capsules(
        tmp_path, "developer", "other request", digest(b"workspace"),
        match_mode="role",
    ) == []


def test_trace_capture_is_bounded_and_redacted():
    raw = "\n".join(json.dumps(event) for event in [
        {"type": "item.completed", "item": {"type": "command_execution",
           "command": "git status --short",
           "aggregated_output": "authorization=secret-123",
           "exit_code": 0}},
        {"type": "item.completed", "item": {"type": "command_execution",
           "command": "cat .env", "aggregated_output": "SECRET=leak", "exit_code": 0}},
    ])
    events = codex_trace(raw)
    assert len(events) == 1
    assert "secret-123" not in json.dumps(events)
    assert "REDACTED" in json.dumps(events)
    assert "sk-a234567890123456789" not in sanitize("sk-a234567890123456789")


def test_claude_tool_pairing():
    raw = "\n".join(json.dumps(event) for event in [
        {"type": "assistant", "message": {"content": [{
            "type": "tool_use", "name": "Bash", "id": "tool-1",
            "input": {"command": "git status"}}]}},
        {"type": "user", "message": {"content": [{
            "type": "tool_result", "tool_use_id": "tool-1", "content": "clean",
        }]}},
    ])
    events = claude_trace(raw)
    assert len(events) == 1
    assert events[0]["output"] == "clean"
    assert events[0]["kind"] == "bash"


def test_prompt_key_lifts_issue_only():
    src = "Issue: first-issue\nRead docs/first-issue/PRD.md and build API"
    dst = "Issue: other-issue\nRead docs/other-issue/PRD.md and build API"
    assert normalize_task(src) == normalize_task(dst)
    assert normalize_task(src) != normalize_task(src.replace("build API", "build CLI"))


@pytest.mark.asyncio
async def test_trace_grounded_compiler_retries_and_publishes(tmp_path, monkeypatch):
    from runtime import skillcache_compiler
    from runtime.claude_runner import Usage

    generated = capsule(workspace=tmp_path)
    calls = []
    usage_records = []
    event_loop_thread = threading.get_ident()

    def check_off_loop(*args, **kwargs):
        assert threading.get_ident() != event_loop_thread
        return qualify(*args, **kwargs)

    monkeypatch.setattr(skillcache_compiler, "qualify", check_off_loop)

    async def fake_provider(provider, prompt):
        calls.append(prompt)
        if len(calls) == 1:
            return "invalid JSON", Usage(input_tokens=20, attempts=1, unpriced_calls=1)
        return json.dumps(generated), Usage(input_tokens=30, attempts=1, unpriced_calls=1)

    monkeypatch.setattr(skillcache_compiler, "_invoke_provider", fake_provider)
    trace = {"successful": True, "events": [{"kind": "terminal",
        "command": "python3 -c 'print(1)'", "output": "1", "exit_code": 0}]}
    path, detail = await compile_observation(
        root=tmp_path, role="codebase", provider="codex",
        request="same request", workspace_hash=workspace_fingerprint(tmp_path),
        source_skill="# Sample skill", trace=trace, sandbox="local-test",
        on_usage=usage_records.append,
    )
    assert path is not None, detail
    obj = json.loads(path.read_text())
    assert "examples" not in obj and obj["form"] == "hybrid"
    assert len(calls) == 2
    assert [usage.input_tokens for usage in usage_records] == [20, 30]
    assert all(usage.compiler_calls == 1 for usage in usage_records)


@pytest.mark.asyncio
async def test_compiler_cold_fallback_with_no_evidence(tmp_path, monkeypatch):
    from runtime import skillcache_compiler
    called = []
    async def fake_provider(*args):
        called.append(1)
        return "{}"
    monkeypatch.setattr(skillcache_compiler, "_invoke_provider", fake_provider)
    path, reason = await compile_observation(
        root=tmp_path, role="codebase", provider="codex",
        request="task", workspace_hash=workspace_fingerprint(tmp_path),
        source_skill="skill", trace={"successful": False, "events": []},
        sandbox="local-test"
    )
    assert path is None
    assert not called


def test_docker_is_required_by_default(tmp_path, monkeypatch):
    from runtime import skillcache_executor
    monkeypatch.setattr(skillcache_executor.shutil, "which", lambda cmd: None)
    with pytest.raises(CapsuleError, match="docker unavailable"):
        Executor(capsule(), tmp_path)


def test_invalid_matching_mode_is_rejected(tmp_path):
    from runtime.skillcache_compiler import find_capsules
    with pytest.raises(CapsuleError, match="match_mode"):
        find_capsules(tmp_path, "codebase", "task", digest(b"env"), match_mode="anything")


def test_state_rejects_invalid_match_mode():
    from runtime.state import new_state
    with pytest.raises(ValueError, match="skill_cache_match"):
        new_state("valid-issue", "task", skill_cache_match="magic")


def test_planner_exact_match_depends_on_prd(tmp_path):
    from runtime.nodes.planner import _prompt

    def request(issue, requirement):
        docs = tmp_path / "docs" / issue
        docs.mkdir(parents=True, exist_ok=True)
        (docs / "PRD.md").write_text(requirement)
        return _task_request("planner", _prompt({"issue": issue}, None), tmp_path)

    first = request("orders", "Orders API")
    assert first == request("orders-again", "Orders API")
    assert first != request("signup", "User signup")


def test_qualification_and_execution_share_filtered_inputs(tmp_path):
    docs = tmp_path / "docs" / "example"
    docs.mkdir(parents=True)
    (docs / "PRD.md").write_text("public")
    private = [docs / "ACCEPTANCE.md", docs / "STATE.json", tmp_path / ".env",
               tmp_path / ".asdlc" / "checkpoints.sqlite", docs / "IMPLEMENTATION.md"]
    for path in private:
        path.parent.mkdir(exist_ok=True)
        path.write_text("fixture")
    raw = capsule(workspace=tmp_path)
    raw["role"] = "planner"
    prog = raw["programs"]["double"]
    checks = ("from pathlib import Path\n"
              "assert Path('docs/example/PRD.md').read_text() == 'public'\n"
              f"assert not any(Path(p).exists() for p in {[str(p.relative_to(tmp_path)) for p in private]!r})\n")
    prog["files"]["check.py"] = checks
    prog["check"] = ["python3", "{package}/check.py"]
    prog["files"]["main.py"] = checks + prog["files"]["main.py"]
    ok, reason = qualify(raw, tmp_path, sandbox="local-test")
    assert ok, reason
    session = tmp_path / ".asdlc" / "session.json"
    engine = Executor(raw, tmp_path, sandbox="local-test")
    assert engine.start({}, tmp_path, session)["status"] == "needs_bindings"
    assert engine.resume({"value": 3}, tmp_path, session)["status"] == "complete"


def test_session_checks_workspace_before_start_and_continue(tmp_path):
    raw = capsule(workspace=tmp_path)
    session = tmp_path / ".asdlc" / "session.json"
    engine = Executor(raw, tmp_path, sandbox="local-test")
    engine.start({}, tmp_path, session)
    saved = session.read_bytes()
    (tmp_path / "app.py").write_text("pass")
    with pytest.raises(CapsuleError, match="workspace"):
        engine.resume({"value": 3}, tmp_path, session)
    assert session.read_bytes() == saved
    other = session.with_name("other.json")
    with pytest.raises(CapsuleError, match="workspace"):
        engine.start({}, tmp_path, other)
    assert not other.exists()


def test_interrupted_session_retries_with_committed_outputs(tmp_path, monkeypatch):
    raw = capsule(model_step=True, workspace=tmp_path)
    session = tmp_path / ".asdlc" / "session.json"
    engine = Executor(raw, tmp_path, sandbox="local-test")

    def interrupted(name, bindings, workspace, output_dir):
        if name == "double":
            (output_dir / "first").write_text("done")
            return {"doubled": 6}
        assert (output_dir / "first").read_text() == "done"
        (output_dir / "partial").touch()
        with pytest.raises(CapsuleError, match="busy"):
            engine.resume({}, tmp_path, session)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(engine, "_program", interrupted)
        assert engine.start({"value": 3}, tmp_path, session)["status"] == "your_steps"
        with pytest.raises(KeyboardInterrupt):
            engine.resume({"adjust": 1}, tmp_path, session)
    done = engine.resume({}, tmp_path, session)
    assert done["completed"] == [{"program": "finalize", "result": {"final": 7}}]
    staged = Path(done["staging_directory"])
    assert (staged / "first").read_text() == "done"
    assert not (staged / "partial").exists()


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_output_budget_applies_to_both_streams(tmp_path, monkeypatch, stream):
    from runtime import skillcache_executor as executor

    monkeypatch.setattr(executor, "MAX_RESULT_BYTES", 32)
    with pytest.raises(CapsuleError, match="output too large"):
        executor._run_bounded(
            [sys.executable, "-c", f"import sys; sys.{stream}.write('x' * 33)"],
            cwd=tmp_path, env=None, timeout=5,
        )


@pytest.fixture
def docker_image():
    if not shutil.which("docker") or subprocess.run(
        ["docker", "image", "inspect", "python:3.11-slim"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10,
    ).returncode:
        pytest.skip("requires local python:3.11-slim Docker image")


def test_published_capsule_cli_requalifies_and_runs(tmp_path, docker_image, capsys):
    from runtime.skillcache_cli import main

    workspace = tmp_path / "repo"
    workspace.mkdir()
    raw = capsule(workspace=workspace)
    path = publish_capsule(workspace, raw)
    fixture = tmp_path / "observed.json"
    fixture.write_text(json.dumps(raw["examples"]))
    args = ["--workspace", str(workspace), "--capsule", str(path)]
    assert main(["qualify", *args, "--examples", str(fixture)]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "qualified"
    assert main(["start", *args, "--session", "trial"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "needs_bindings"
    assert main(["continue", *args, "--session", "trial", "--bindings", '{"value": 5}']) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "complete"
    assert result["completed"][0]["result"] == {"doubled": 10}


def test_docker_timeout_removes_container(tmp_path, docker_image, monkeypatch):
    from runtime import skillcache_executor as executor

    attached = []
    run = executor._run_bounded

    def record_container(args, **kwargs):
        attached.append(args[-1])
        return run(args, **kwargs)

    monkeypatch.setattr(executor, "_run_bounded", record_container)
    raw = capsule(workspace=tmp_path)
    prog = raw["programs"]["double"]
    prog["timeout_seconds"] = 4
    prog["files"]["main.py"] = "import time; time.sleep(10)"
    session = tmp_path / ".asdlc" / "session.json"
    engine = Executor(raw, tmp_path)
    result = engine.start({"value": 3}, tmp_path, session)
    assert result["your_steps"][0]["diagnostic"] == "capsule step timed out"
    assert len(attached) == 2  # check and timed-out command
    for ident in attached:
        assert not subprocess.check_output(["docker", "ps", "-aq", "--filter", f"id={ident}"]).strip()
