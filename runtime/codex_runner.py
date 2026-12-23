"""Noninteractive Codex CLI adapter with Claude-compatible AgentResult.

Uses codex exec --json, explicitly providing the existing agent role instructions
as prompt content. Codex CLI does not enforce Claude Code hooks/tool allowlists.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

from .agent_loader import AgentDef, build_system_prompt, load_agent
from .claude_runner import AgentResult, Usage, extract_verdict
from .config import Config


def _is_git_workspace(path: Path) -> bool:
    return any((p / ".git").exists() for p in (path, *path.parents))


def codex_sandbox(agent: AgentDef) -> str:
    # Bash may write temporary files or run tests.
    return "workspace-write" if set(agent.tools) & {"Write", "Edit", "Bash"} else "read-only"


def build_codex_command(agent: AgentDef, config: Config) -> list[str]:
    sandbox = codex_sandbox(agent)
    mode = "true" if config.code_mode else "false"
    args = [
        "codex", "exec", "--json", "--sandbox", sandbox, "--ephemeral",
        "-c", "approval_policy=never",
        "-c", f"features.code_mode={mode}",
        "-c", f"features.code_mode_only={mode}",
    ]
    if agent.model:
        args.extend(["--model", agent.model])
    if not _is_git_workspace(config.repo_root):
        args.append("--skip-git-repo-check")
    args.append("-")  # pass prompt via stdin (not a shell command)
    return args


def parse_codex_events(output: str, model: str | None = None) -> tuple[str, Usage]:
    """Extract the final agent message and real usage from Codex JSONL."""
    message = ""
    usage = Usage(model=model, provider="codex", attempts=1, unpriced_calls=1)
    errors: list[str] = []
    completed = False
    missing_counts = False
    for line in output.splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        event_type = event.get("type")
        if event_type == "item.completed":
            item = event.get("item")
            if isinstance(item, dict) and item.get("type") == "agent_message":
                message = str(item.get("text") or "")
        elif event_type == "turn.completed":
            completed = True
            counts = event.get("usage") or {}
            if not isinstance(counts, dict) or not {"input_tokens", "output_tokens", "cached_input_tokens"} <= counts.keys():
                missing_counts = True
            if isinstance(counts, dict):
                usage.input_tokens += int(counts.get("input_tokens") or 0)
                usage.output_tokens += int(counts.get("output_tokens") or 0)
                usage.cache_read_tokens += int(counts.get("cached_input_tokens") or 0)
            usage.num_turns += 1
        elif event_type in {"turn.failed", "error"}:
            raw = event.get("error") or event.get("message") or "Codex turn failed"
            errors.append(str(raw)[-1000:])
    if errors:
        raise RuntimeError("codex CLI reported error: " + "; ".join(errors[-2:]))
    if not completed:
        raise RuntimeError("codex CLI returned no completed turn")
    if not message:
        raise RuntimeError("codex CLI returned no final agent message")
    usage.unmeasured_calls = int(missing_counts)
    # Codex JSONL provides token counts but not a verified monetary price.
    return message, usage


async def _communicate(process, prompt: bytes, progress: Path) -> tuple[bytes, bytes]:
    async def read_stdout():
        output = bytearray()
        pending = b""
        count = 0
        while chunk := await process.stdout.read(65536):
            output.extend(chunk)
            lines = (pending + chunk).split(b"\n")
            pending = lines.pop()
            for line in lines:
                try:
                    event = json.loads(line)
                except (ValueError, UnicodeDecodeError):
                    continue
                if not isinstance(event, dict):
                    continue
                kind = event.get("type")
                if not isinstance(kind, str) or kind not in {
                    "thread.started", "turn.started", "turn.completed", "turn.failed",
                    "item.started", "item.completed", "item.updated", "error",
                }:
                    continue
                count += 1
                item = event.get("item")
                item_kind = item.get("type") if isinstance(item, dict) else None
                if not isinstance(item_kind, str) or item_kind not in {
                    "agent_message", "command_execution", "file_change", "mcp_tool_call",
                    "reasoning", "web_search", "todo_list", "error",
                }:
                    item_kind = None
                progress.write_text(json.dumps({
                    "events": count, "type": kind, "item_type": item_kind,
                    "updated_at": time.time(),
                }))
        return bytes(output)

    async def send_prompt():
        try:
            process.stdin.write(prompt)
            await process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            process.stdin.close()

    stdout, stderr, _ = await asyncio.gather(
        read_stdout(), process.stderr.read(), send_prompt()
    )
    await process.wait()
    return stdout, stderr


async def _run_session(prompt: str, agent: AgentDef, config: Config) -> tuple[str, Usage]:
    instructions = build_system_prompt(agent, config)
    full_prompt = (
        instructions + "\n\nFinish with a JSON object containing status, artifacts and issues. "
        "Use APPROVED, NEEDS_FIX or FAILED as the status."
        + "\n\n## Current task\n" + prompt
    )
    args = build_codex_command(agent, config)
    env = dict(os.environ)
    env["PATH"] = os.path.dirname(sys.executable) + os.pathsep + env.get("PATH", "")
    try:
        process = await asyncio.create_subprocess_exec(
            *args,
            cwd=str(config.repo_root),
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError:
        raise RuntimeError("codex CLI not found on PATH - install/authenticate Codex") from None

    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="asdlc-codex-", dir="/tmp") as directory:
        progress = Path(directory) / "progress.json"
        print(f"Codex progress ({agent.name}): {progress}", file=sys.stderr, flush=True)
        stdout, stderr = await _communicate(process, full_prompt.encode("utf-8"), progress)
    if config.skill_cache_full and process.returncode == 0:
        from .skillcache_capture import record_raw
        record_raw("codex", stdout.decode("utf-8", "replace"))
    if process.returncode != 0:
        hint = " (If Code Mode is unavailable, set ASDLC_CODE_MODE=0.)" if config.code_mode else ""
        details = stderr.decode("utf-8", "replace")[-1500:].rstrip()
        raise RuntimeError(f"codex CLI exited {process.returncode}: {details}{hint}")
    message, usage = parse_codex_events(stdout.decode("utf-8", "replace"), agent.model)
    usage.duration_ms = round((time.monotonic() - started) * 1000)
    return message, usage


async def run_agent(node: str, prompt: str, config: Config) -> AgentResult:
    agent = load_agent(node, config)
    first_text, first_usage = await _run_session(prompt, agent, config)
    first = extract_verdict(first_text)
    if first is not None:
        first.usage = first_usage
        return first
    retry_text, retry_usage = await _run_session(
        prompt + '\n\nIMPORTANT: Finish with ONLY a valid JSON verdict: '
        + '{"status":"APPROVED|NEEDS_FIX|FAILED","artifacts":[],"issues":[]}',
        agent, config,
    )
    usage = first_usage.merge(retry_usage)
    result = extract_verdict(retry_text)
    if result is None:
        return AgentResult(
            status="FAILED",
            raw_text=first_text + "\n---retry---\n" + retry_text,
            usage=usage,
        )
    result.usage = usage
    return result
