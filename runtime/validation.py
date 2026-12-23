"""Deterministic validation: parse PLAN.md validation commands and run them.

This is the heart of the determinism win. In the native pipeline the developer
agent is *asked* to run validation and paste output — fabrication is possible.
Here the graph itself runs each ``Validation:`` command via subprocess and
records the real exit code and output as a fact in state.
"""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from uuid import uuid4
from contextlib import contextmanager
from pathlib import Path
from string import Template
from typing import Any, Iterator

# Mirror of .claude/hooks/block-destructive.sh — even though commands come from
# our own PLAN.md, we never run obviously destructive ones. Keep this list in
# sync with that hook so graph-run validation is no weaker than interactive use.
_DENY_PATTERNS = (
    "rm -rf /",
    "rm -rf ~",
    "git push --force",
    "git push -f",
    "git reset --hard",
    "> /dev/sda",
    "mkfs",
    "dd if=",
)

_FIELD_RE = re.compile(
    r"^\s*[-*]?\s*(Validation|Acceptance|Type|E2E|E2ETimeout|Start|StartTimeout|Healthcheck|Stop):[ \t]*(.*?)[ \t]*$",
    re.MULTILINE,
)


def unquote(value: str) -> str:
    """Drop the code span around a whole value; a bare fence opener is not a value."""
    value = value.strip()
    span = re.fullmatch(r"(`+)([^`]*)\1", value)
    if span:
        return span.group(2).strip()
    return "" if value.startswith("```") else value


def parse_fields(text: str) -> dict[str, list[str]]:
    """Extract ``Key: value`` lines (PLAN/ACCEPTANCE/TEST_STRATEGY) by key.

    Values may be wrapped in backticks; each key keeps document order,
    de-duplicated. Empty command values are dropped.
    """
    fields: dict[str, list[str]] = {}
    for match in _FIELD_RE.finditer(text):
        value = unquote(match.group(2))
        key = match.group(1)
        if (value or key == "E2ETimeout") and value not in fields.setdefault(key, []):
            fields[key].append(value)
    return fields


def parse_validation_commands(plan_text: str) -> list[str]:
    """Runnable commands from PLAN.md (``Validation:``) / ACCEPTANCE.md (``Acceptance:``)."""
    fields = parse_fields(plan_text)
    commands: list[str] = []
    for cmd in fields.get("Validation", []) + fields.get("Acceptance", []):
        if cmd not in commands:
            commands.append(cmd)
    return commands


def load_strategy(docs: Path) -> dict[str, list[str]]:
    plan = docs / "PLAN.md"
    fields = parse_fields(plan.read_text(encoding="utf-8")) if plan.is_file() else {}
    legacy = docs / "TEST_STRATEGY.md"
    # Existing checkpoints may still store the app commands in a separate file.
    if not fields.get("Type") and legacy.is_file():
        legacy_fields = parse_fields(legacy.read_text(encoding="utf-8"))
        if "E2ETimeout" in fields:
            legacy_fields["E2ETimeout"] = fields["E2ETimeout"]
        return legacy_fields
    return fields


def is_destructive(command: str) -> bool:
    return any(pat in command for pat in _DENY_PATTERNS)


def _as_text(stream: Any) -> str:
    """Coerce a captured stream (str, bytes, or None) to text."""
    if stream is None:
        return ""
    if isinstance(stream, bytes):
        return stream.decode("utf-8", "replace")
    return str(stream)


def _bounded_output(output: str, limit: int) -> str:
    if len(output) <= limit:
        return output
    marker = "\n[... output omitted ...]\n"
    half = (limit - len(marker)) // 2
    return output[:half] + marker + output[-half:]


def run_command(command: str, cwd: Path, timeout: int = 600, *, env=None) -> dict[str, Any]:
    """Run one shell command, capturing real output. Never raises on non-zero exit."""
    if is_destructive(command):
        return {
            "command": command,
            "exit_code": -1,
            "output": "BLOCKED: destructive command refused by validation guardrail",
            "passed": False,
        }
    try:
        proc = subprocess.run(
            command,
            shell=True,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
        output = (proc.stdout or "") + (proc.stderr or "")
        return {
            "command": command,
            "exit_code": proc.returncode,
            "output": _bounded_output(output, 8000),
            "passed": proc.returncode == 0,
        }
    except subprocess.TimeoutExpired as exc:
        # Surface whatever the command printed before it was killed — a hung
        # validation is far easier to diagnose with its partial output. The
        # captured streams on TimeoutExpired can be bytes even with text=True.
        partial = _as_text(exc.stdout) + _as_text(exc.stderr)
        return {
            "command": command,
            "exit_code": -1,
            "output": f"TIMEOUT after {timeout}s\n{_bounded_output(partial, 4000)}".rstrip(),
            "passed": False,
        }
    except OSError as exc:
        # e.g. command too long, or the shell itself cannot be spawned.
        return {
            "command": command,
            "exit_code": -1,
            "output": f"ERROR: could not run command: {exc}",
            "passed": False,
        }


MISCONFIGURED = "MISCONFIGURED"


def misconfigured(reason: str) -> dict[str, dict[str, Any]]:
    """A gate with nothing to run must block, not pass: synthesize a failing check."""
    return {
        MISCONFIGURED: {
            "command": MISCONFIGURED,
            "exit_code": -1,
            "output": f"no runnable checks: {reason}",
            "passed": False,
        }
    }


def run_validation(plan_path: Path, cwd: Path, timeout: int = 600) -> dict[str, dict[str, Any]]:
    """Parse PLAN.md and run every validation command. Keyed by command string."""
    if not plan_path.is_file():
        return misconfigured(f"{plan_path.name} not found")
    commands = parse_validation_commands(plan_path.read_text(encoding="utf-8"))
    if not commands:
        return misconfigured(f"no `Validation:` lines in {plan_path.name}")
    return run_with_app(commands, {}, cwd, timeout)


def all_passed(results: dict[str, dict[str, Any]]) -> bool:
    """All results passed. Gates never pass an empty set: they synthesize MISCONFIGURED first."""
    if not results:
        return True
    return all(r.get("passed") for r in results.values())


class AppStartError(RuntimeError):
    """The app declared by TEST_STRATEGY.md did not come up healthy."""


def _healthy(check: str, cwd: Path, env) -> bool:
    if check.startswith(("http://", "https://")):
        check = Template(check).safe_substitute(env)
        try:
            with urllib.request.urlopen(check, timeout=3) as resp:  # noqa: S310 - local healthcheck
                return 200 <= resp.status < 400
        except OSError:
            return False
    return run_command(check, cwd, timeout=30, env=env)["passed"]


def _kill_group(proc: subprocess.Popen) -> None:
    for sig, wait in ((signal.SIGTERM, 10), (signal.SIGKILL, 5)):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            return
        except PermissionError as exc:
            raise AppStartError(f"could not stop app process group {proc.pid}: {exc}") from exc
        try:
            proc.wait(timeout=wait)
            return
        except subprocess.TimeoutExpired:
            continue
    raise AppStartError(f"app process {proc.pid} did not exit after SIGKILL")


@contextmanager
def _test_env(start_app):
    with tempfile.TemporaryDirectory(prefix="asdlc-test-") as data:
        env = {
            **os.environ,
            "ASDLC_TEST_DATA_DIR": data,
            "ASDLC_TEST_RUN_ID": uuid4().hex,
            "TMPDIR": data,
        }
        env.pop("ASDLC_TEST_PORT", None)
        if not start_app:
            yield env
            return
        lock_dir = Path(tempfile.gettempdir()) / f"asdlc-test-ports-{os.getuid()}"
        lock_dir.mkdir(mode=0o700, exist_ok=True)
        for _ in range(32):
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
                lock = (lock_dir / str(port)).open("a")
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    lock.close()
                    continue
            with lock:
                yield {**env, "ASDLC_TEST_PORT": str(port)}
            return
        raise AppStartError("could not reserve a port for the test app")


@contextmanager
def _app_lock(start_app):
    path = os.environ.get("ASDLC_APP_LOCK") if start_app else None
    if not path:
        yield
        return
    with open(path, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


@contextmanager
def running_app(
    strategy: dict[str, list[str]], cwd: Path, start_timeout: int = 90
) -> Iterator[dict[str, str]]:
    start = (strategy.get("Start") or [None])[0]
    with _app_lock(bool(start)), _test_env(bool(start)) as env:
        if start:
            if strategy.get("StartTimeout"):
                value = strategy["StartTimeout"][0]
                if not value.isascii() or not value.isdecimal() or len(value) > 4 or int(value) == 0:
                    raise AppStartError("StartTimeout must be a positive number of seconds (1–9999)")
                start_timeout = int(value)
            with _running_app(strategy, cwd, start, start_timeout, env):
                yield env
        else:
            yield env


@contextmanager
def _running_app(strategy, cwd, start, start_timeout, env) -> Iterator[None]:
    """Boot the app (``Start``), wait for ``Healthcheck``, tear it down after.

    No ``Start`` declared (cli/library) -> no-op. Refuses to start when the
    healthcheck already answers, so a stale server is never mistaken for ours.
    """
    check = (strategy.get("Healthcheck") or [None])[0]
    stop = (strategy.get("Stop") or [None])[0]
    for cmd in (start, stop):
        if cmd and is_destructive(cmd):
            raise AppStartError(f"BLOCKED: destructive command refused: {cmd}")
    if check and _healthy(check, cwd, env):
        raise AppStartError(f"healthcheck {check} already answers before Start - stale server or port in use")

    with tempfile.TemporaryFile() as log:
        proc = subprocess.Popen(
            start, shell=True, cwd=str(cwd), stdin=subprocess.DEVNULL,
            stdout=log, stderr=subprocess.STDOUT, start_new_session=True, env=env,
        )

        def tail() -> str:
            log.seek(0)
            return log.read().decode("utf-8", "replace")[-4000:]

        try:
            deadline = time.monotonic() + start_timeout
            while check:
                if proc.poll() is not None:
                    raise AppStartError(f"app exited early (code {proc.returncode}):\n{tail()}")
                if _healthy(check, cwd, env):
                    break
                if time.monotonic() > deadline:
                    raise AppStartError(f"app not healthy after {start_timeout}s:\n{tail()}")
                time.sleep(0.5)
            yield
        finally:
            stopped = False
            if stop and run_command(stop, cwd, timeout=30, env=env)["passed"]:
                try:
                    proc.wait(timeout=5)
                    stopped = True
                except subprocess.TimeoutExpired:
                    pass
            if not stopped:
                _kill_group(proc)


def run_with_app(
    commands: list[str],
    strategy: dict[str, list[str]],
    cwd: Path,
    timeout: int = 600,
    start_timeout: int = 90,
) -> dict[str, dict[str, Any]]:
    """Run ``commands`` while the declared app is up. Keyed by command string."""
    if strategy.get("E2ETimeout"):
        value = strategy["E2ETimeout"][0]
        try:
            if not value.isascii() or not value.isdecimal() or (timeout := int(value)) <= 0:
                raise ValueError
        except ValueError:
            return misconfigured("E2ETimeout must be a positive integer in seconds")
    results = {}
    try:
        with running_app(strategy, cwd, start_timeout) as env:
            results = {cmd: run_command(cmd, cwd, timeout, env=env) for cmd in commands}
    except AppStartError as exc:
        key = "app teardown" if results else (strategy.get("Start") or ["app start"])[0]
        results[key] = {"command": key, "exit_code": -1, "output": str(exc), "passed": False}
    return results


def main(argv: list[str] | None = None) -> int:
    """``asdlc-e2e <issue> -- <cmd...>``: run one command against the booted app."""
    from .checkpoint import open_checkpointer
    from .config import load_config
    from .graph import build_graph
    from .state import validate_issue
    from .worktrees import saved_checkout

    parser = argparse.ArgumentParser(prog="asdlc-e2e", description=main.__doc__)
    parser.add_argument("issue")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = " ".join(args.command[1:] if args.command[:1] == ["--"] else args.command)
    if not command:
        parser.error("a command is required after --")

    config = load_config()
    issue = validate_issue(args.issue)

    async def checkout():
        if config.checkpoint_backend == "sqlite" and not config.sqlite_path.is_file():
            return config
        async with open_checkpointer(config) as cp:
            graph = build_graph(config, checkpointer=cp)
            snapshot = await graph.aget_state({"configurable": {"thread_id": issue}})
            return saved_checkout(config, snapshot.values)

    try:
        config = asyncio.run(checkout())
    except RuntimeError as exc:
        parser.exit(1, f"error: {exc}\n")
    strategy = load_strategy(config.docs_for(issue))
    result = next(iter(run_with_app([command], strategy, config.repo_root).values()))
    print(result["output"])
    return result["exit_code"] if result["exit_code"] > 0 else (0 if result["passed"] else 1)


if __name__ == "__main__":
    sys.exit(main())
