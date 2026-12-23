"""Developer node — implements code (normal mode) or fixes blocking issues (fix mode).

Mode is decided by ``iteration``: iteration 0 is the first implementation pass;
any later entry (re-entered from the fix-loop) is scoped to the blocking issues
recorded by the review agents.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

from ..config import Config
from ..metrics import build_metric
from ..state import PipelineState
from ._common import Runner, base_update


_HELD_OUT_NOTE = (
    "Do NOT read docs/{issue}/ACCEPTANCE.md — it is a held-out acceptance suite "
    "graded independently. Implement to the PRD criteria, not to those tests."
)

_VALIDATION_HANDOFF = (
    "Run sandbox-compatible validation and capture real output. "
    "The host runtime runs the declared E2E checks and any PLAN.md validation requiring "
    "loopback, Docker, or other unavailable host capabilities. Mark those checks pending "
    "host validation. Approve handoff if implementation is ready and only host checks remain. "
    "Report genuine implementation failures. "
)


def _normal_prompt(issue: str) -> str:
    return (
        f"Issue: {issue}\n"
        f"Implement docs/{issue}/PLAN.md, including its binding Decisions (ADR.md in older plans), "
        f"to docs/{issue}/PRD.md acceptance criteria. "
        f"If docs/{issue}/SPECIFICATIONS.md exists, read it and implement its "
        f"Given/When/Then scenarios; never modify SPECIFICATIONS.md, PRD.md, "
        f"or docs/{issue}/specs/ (approved immutable contract). Write code files and "
        f"docs/{issue}/IMPLEMENTATION.md. Make every `E2E:` command in PLAN.md pass "
        f"(use TEST_STRATEGY.md for older plans). "
        f"{_VALIDATION_HANDOFF}"
        f"{_HELD_OUT_NOTE.format(issue=issue)} "
        f"End with your JSON verdict."
    )


def _failure_summary(result: dict[str, Any]) -> str:
    from ..skillcache_trace import sanitize

    lines = sanitize(str(result.get("output", "")), limit=8000).splitlines()
    error = next((i for i, line in enumerate(lines) if re.search(
        r"\b(?:error|failed|failure|assertion|timeout|exception|traceback|blocked)\b"
        r"|^\s*E\s|\w+(?:Error|Exception):", line, re.I,
    )), None)
    if error is None:
        excerpt = "\n".join(line for line in lines if line.strip())[:500]
    else:
        excerpt = "\n".join(line[:200] for line in lines[max(0, error - 1):error + 3])
    log_path = result.get("output_path")
    log = f"Captured output: {log_path}\n" if log_path else ""
    return f"\n$ {result['command']} (exit {result.get('exit_code', 'unknown')})\n{log}{excerpt}\n"


def _fix_prompt(
    issue: str,
    failing: list[str],
    validation: dict[str, dict[str, Any]],
    config: Config,
) -> str:
    docs = config.docs_for(issue)
    sources = " and ".join(
        f"docs/{issue}/{name}.md" for name in ("REVIEW", "QA") if (docs / f"{name}.md").is_file()
    )
    failed = "".join(
        _failure_summary(r)
        for r in validation.values()
        if not r.get("passed")
    )
    return (
        f"Issue: {issue}\n"
        f"FIX MODE. Failing agents: {', '.join(failing) or 'unknown'}.\n"
        + (f"Read {sources} and address ONLY the blocking issues listed there. " if sources else "")
        + f"Address ONLY these blocking issues. "
        f"Do not change unrelated files or approved specs/tests under docs/{issue}/specs/. "
        f"Fix failing public specification checks by changing implementation, not the tests. "
        f"{_VALIDATION_HANDOFF}"
        f"{_HELD_OUT_NOTE.format(issue=issue)} "
        f"Update docs/{issue}/IMPLEMENTATION.md. End with your JSON verdict."
        + (f"\n\nFailed validation/e2e commands:{failed}" if failed else "")
    )


def head_sha(repo_root: Path) -> str | None:
    """Current HEAD, or None outside git / before the first commit."""
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "HEAD"], capture_output=True, text=True
    )
    return proc.stdout.strip() or None if proc.returncode == 0 else None


def make_developer_node(config: Config, runner: Runner):
    async def _node(state: PipelineState) -> dict[str, Any]:
        issue = state["issue"]
        fix_mode = state.get("iteration", 0) > 0
        if fix_mode:
            prompt = _fix_prompt(issue, state.get("failing_agents", []), state.get("validation", {}), config)
            phase = "fix"
        else:
            prompt = _normal_prompt(issue)
            phase = "implement"
        base_sha = state.get("base_sha") if fix_mode else head_sha(config.repo_root)
        result = await runner("developer", prompt, config)
        metric = build_metric("developer", result.status, result.usage, state.get("iteration", 0))
        update = base_update(state, phase, config, metric=metric)
        update["base_sha"] = base_sha
        update["verdicts"] = {"developer": result.status}
        update["artifacts"] = result.artifacts  # reducer union-appends
        return update

    return _node
