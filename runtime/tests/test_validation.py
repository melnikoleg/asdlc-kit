"""Deterministic validation parsing and execution."""

from __future__ import annotations

import re
from pathlib import Path

from runtime.validation import (
    _DENY_PATTERNS,
    MISCONFIGURED,
    all_passed,
    is_destructive,
    parse_validation_commands,
    run_command,
    run_validation,
)

PLAN = """\
## Phase 1 — setup
- Validation: echo ok
## Phase 2 — build
Validation: `python3 -c "print(1)"`
## Phase 3 — duplicate ignored
Validation: echo ok
"""


def test_parses_inline_and_backticked_commands():
    cmds = parse_validation_commands(PLAN)
    assert cmds == ["echo ok", 'python3 -c "print(1)"']  # de-duplicated, ordered


def test_passing_command(tmp_path):
    res = run_command("true", tmp_path)
    assert res["passed"] and res["exit_code"] == 0


def test_failing_command_is_recorded_not_raised(tmp_path):
    res = run_command("false", tmp_path)
    assert res["passed"] is False
    assert res["exit_code"] == 1


def test_destructive_command_blocked(tmp_path):
    assert is_destructive("rm -rf /")
    res = run_command("rm -rf /", tmp_path)
    assert res["passed"] is False
    assert "BLOCKED" in res["output"]


def test_deny_patterns_match_shell_hook():
    # _DENY_PATTERNS mirrors .claude/hooks/block-destructive.sh; parse the
    # hook's `for pat in "…" "…"` line so any drift fails this test.
    hook = Path(__file__).resolve().parents[2] / ".claude" / "hooks" / "block-destructive.sh"
    match = re.search(r'^for pat in (.+); do$', hook.read_text(encoding="utf-8"), re.MULTILINE)
    assert match, "could not find deny-pattern list in block-destructive.sh"
    hook_patterns = re.findall(r'"([^"]+)"', match.group(1))
    assert set(hook_patterns) == set(_DENY_PATTERNS)
    for pat in hook_patterns:
        assert is_destructive(f"prefix; {pat} suffix"), pat


def test_timeout_records_partial_output(tmp_path):
    res = run_command("echo partial-marker; sleep 5", tmp_path, timeout=1)
    assert res["passed"] is False
    assert res["exit_code"] == -1
    assert "TIMEOUT" in res["output"]
    assert "partial-marker" in res["output"]


def test_all_passed_semantics():
    assert all_passed({}) is True  # vacuous; gates feed MISCONFIGURED instead of {}
    assert all_passed({"a": {"passed": True}}) is True
    assert all_passed({"a": {"passed": True}, "b": {"passed": False}}) is False


def test_run_validation_reads_plan(tmp_path):
    plan = tmp_path / "PLAN.md"
    plan.write_text("Validation: true\nValidation: false\n")
    results = run_validation(plan, tmp_path)
    assert results["true"]["passed"] is True
    assert results["false"]["passed"] is False
    assert all_passed(results) is False


def test_missing_plan_is_misconfigured(tmp_path):
    results = run_validation(tmp_path / "nope.md", tmp_path)
    assert list(results) == [MISCONFIGURED]
    assert results[MISCONFIGURED]["passed"] is False
    assert "not found" in results[MISCONFIGURED]["output"]


def test_plan_without_validation_lines_is_misconfigured(tmp_path):
    plan = tmp_path / "PLAN.md"
    plan.write_text("## Phase 1\nJust prose, no commands.\n")
    results = run_validation(plan, tmp_path)
    assert results[MISCONFIGURED]["passed"] is False
    assert all_passed(results) is False


# --- e2e app lifecycle -------------------------------------------------------

import socket
import sys

import pytest

from runtime.validation import (
    AppStartError,
    load_strategy,
    main,
    parse_fields,
    run_with_app,
    running_app,
)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _server_strategy(port: int) -> dict:
    return {
        "Start": [f"{sys.executable} -m http.server {port} --bind 127.0.0.1"],
        "Healthcheck": [f"http://127.0.0.1:{port}/"],
    }


def test_parse_fields_collects_all_keys():
    text = "Type: http-api\nStart: `run app`\nHealthcheck: http://x/h\nE2E: pytest -q\nE2E: pytest -q\nStop:\n"
    fields = parse_fields(text)
    assert fields["Start"] == ["run app"]
    assert fields["E2E"] == ["pytest -q"]  # de-duplicated
    assert "Stop" not in fields  # empty value dropped


def test_load_strategy_missing_file(tmp_path):
    assert load_strategy(tmp_path) == {}


def test_load_strategy_preserves_older_issues(tmp_path):
    plan = tmp_path / "PLAN.md"
    plan.write_text("Validation: true\n")
    (tmp_path / "TEST_STRATEGY.md").write_text("Start: old-app\nE2E: old-test\n")
    assert load_strategy(tmp_path)["E2E"] == ["old-test"]

    plan.write_text("Type: http-api\nE2E: new-test\n")
    assert load_strategy(tmp_path)["E2E"] == ["new-test"]
    assert "Start" not in load_strategy(tmp_path)


@pytest.mark.parametrize(("field", "seconds"), [("", 600), ("E2ETimeout: `900`", 900)])
def test_run_with_app_uses_plan_e2e_timeout(tmp_path, monkeypatch, field, seconds):
    from subprocess import TimeoutExpired
    from unittest.mock import Mock

    (tmp_path / "PLAN.md").write_text(f"E2E: first\nE2E: second\n{field}\n")
    strategy = load_strategy(tmp_path)
    run = Mock(side_effect=[
        TimeoutExpired("first", seconds, output=b"partial"),
        TimeoutExpired("second", seconds),
    ])
    monkeypatch.setattr("runtime.validation.subprocess.run", run)

    results = run_with_app(strategy["E2E"], strategy, tmp_path)

    assert [call.kwargs["timeout"] for call in run.call_args_list] == [seconds, seconds]
    assert results["first"]["output"] == f"TIMEOUT after {seconds}s\npartial"
    assert results["second"]["exit_code"] == -1


@pytest.mark.parametrize("value", ["", "0", "-1", "1.5", "invalid"])
def test_run_with_app_rejects_invalid_e2e_timeout(tmp_path, monkeypatch, value):
    from unittest.mock import Mock

    run = Mock()
    monkeypatch.setattr("runtime.validation.running_app", run)
    strategy = parse_fields(f"E2ETimeout: {value}\nE2E: true")

    result = run_with_app(strategy["E2E"], strategy, tmp_path)[MISCONFIGURED]

    assert not result["passed"]
    assert "E2ETimeout must be a positive integer" in result["output"]
    run.assert_not_called()


def test_run_with_app_hits_running_server_then_stops_it(tmp_path):
    port = _free_port()
    strategy = _server_strategy(port)
    cmd = f"curl -sf http://127.0.0.1:{port}/ -o /dev/null"
    res = run_with_app([cmd], strategy, tmp_path, start_timeout=30)
    assert res[cmd]["passed"] is True
    # The shell and its child may take a moment to release the listening
    # socket after the process group receives SIGTERM on loaded CI hosts.
    import time
    deadline = time.monotonic() + 3
    while True:
        try:
            connection = socket.create_connection(("127.0.0.1", port), timeout=0.25)
        except OSError:
            break
        connection.close()
        if time.monotonic() >= deadline:
            pytest.fail(f"server still listening on port {port} after shutdown")
        time.sleep(0.05)


def test_no_start_runs_commands_plainly(tmp_path):
    res = run_with_app(["true", "false"], {}, tmp_path)
    assert res["true"]["passed"] and not res["false"]["passed"]


def test_start_that_exits_early_is_a_failing_record(tmp_path):
    strategy = {"Start": ["echo boom; exit 3"], "Healthcheck": ["http://127.0.0.1:1/"]}
    res = run_with_app(["true"], strategy, tmp_path, start_timeout=10)
    (rec,) = res.values()
    assert rec["passed"] is False and "boom" in rec["output"]


def test_unhealthy_app_times_out_and_is_killed(tmp_path):
    strategy = {"Start": ["sleep 30"], "Healthcheck": [f"http://127.0.0.1:{_free_port()}/"]}
    res = run_with_app(["true"], strategy, tmp_path, start_timeout=1)
    (rec,) = res.values()
    assert rec["passed"] is False and "not healthy" in rec["output"]


def test_stale_server_is_refused(tmp_path):
    port = _free_port()
    strategy = _server_strategy(port)
    with running_app(strategy, tmp_path, start_timeout=30):
        with pytest.raises(AppStartError, match="already answers"):
            with running_app(strategy, tmp_path, start_timeout=5):
                pass


def test_stop_command_runs(tmp_path):
    marker = tmp_path / "stopped"
    port = _free_port()
    strategy = {**_server_strategy(port), "Stop": [f"touch {marker}"]}
    run_with_app(["true"], strategy, tmp_path, start_timeout=30)
    assert marker.exists()


def test_successful_stop_does_not_signal_exited_process_group(monkeypatch, tmp_path):
    def deny_signal(*args):
        raise PermissionError("process group signals are restricted")

    monkeypatch.setattr("runtime.validation.os.killpg", deny_signal)
    strategy = {"Start": ["true"], "Stop": ["true"]}
    results = run_with_app(["true"], strategy, tmp_path)
    assert results["true"]["passed"] is True


def test_destructive_start_is_blocked(tmp_path):
    res = run_with_app(["true"], {"Start": ["rm -rf / "]}, tmp_path)
    (rec,) = res.values()
    assert rec["passed"] is False and "BLOCKED" in rec["output"]


def test_asdlc_e2e_main_passes_exit_code(monkeypatch, tmp_path, capsys):
    (tmp_path / ".claude").mkdir()
    monkeypatch.setenv("ASDLC_REPO_ROOT", str(tmp_path))
    assert main(["demo", "--", "true"]) == 0
    assert main(["demo", "--", "exit 7"]) == 7


def test_fix_prompt_preserves_early_failure_and_links_captured_output(tmp_path):
    from dataclasses import replace
    import sys

    from runtime.config import load_config
    from runtime.nodes.developer import _fix_prompt
    from runtime.nodes.validate import _save_logs

    config = replace(load_config(), repo_root=tmp_path)
    command = f"""{sys.executable} -c "print('ValueError: first failure'); print('x' * 12000); exit(7)" """
    result = run_command(command, tmp_path)
    assert result["exit_code"] == 7
    assert len(result["output"]) <= 8000
    results = {"check": result}
    _save_logs(results, config, "issue", include_passes=False)
    log = tmp_path / result["output_path"]
    assert "first failure" in log.read_text()
    prompt = _fix_prompt("issue", ["developer"], results, config)
    assert "ValueError: first failure" in prompt
    assert "(exit 7)" in prompt and result["output_path"] in prompt
    assert len(prompt) < 1500


def test_teardown_permission_error_preserves_command_results(monkeypatch, tmp_path):
    from contextlib import contextmanager
    from types import SimpleNamespace
    from runtime.validation import _kill_group

    def deny_signal(*args):
        raise PermissionError("restricted")

    @contextmanager
    def app(*args):
        yield {}
        _kill_group(SimpleNamespace(pid=123))

    monkeypatch.setattr("runtime.validation.os.killpg", deny_signal)
    monkeypatch.setattr("runtime.validation.running_app", app)
    results = run_with_app(["true", "false"], {}, tmp_path)
    assert results["true"]["passed"] and not results["false"]["passed"]
    assert not results["app teardown"]["passed"]
    assert "123" in results["app teardown"]["output"]
