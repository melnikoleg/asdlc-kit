"""Deterministic validation gate node + routing.

Runs the PLAN.md validation commands, then its ``E2E:`` commands
against the booted app (real subprocess output). On pass →
parallel review fan-out. On fail → back to the developer in fix mode, unless
the iteration budget is exhausted, in which case → escalate.
"""

from __future__ import annotations

import re
import shutil
import socket
import tempfile
from pathlib import Path
from typing import Any

from ..config import Config
from ..specifications import SPEC_TAMPERED, SPEC_INVALID, run_specifications
from ..state import PipelineState, now_iso, review_agents
from ..validation import MISCONFIGURED, all_passed, load_strategy, run_validation, run_with_app
from ._common import base_update


ENVIRONMENT_BLOCKED = "ENVIRONMENT_BLOCKED"
NON_RETRYABLE_CHECKS = {ENVIRONMENT_BLOCKED, MISCONFIGURED, SPEC_TAMPERED, SPEC_INVALID}


def uses_http(strategy: dict[str, list[str]]) -> bool:
    return "http-api" in strategy.get("Type", []) or any(
        check.startswith(("http://", "https://")) for check in strategy.get("Healthcheck", [])
    )


def http_environment_error(commands: list[str]) -> str | None:
    for binary in ("python", "python3"):
        if any(re.search(rf"(?:^|[;&|]\s*){binary}\s", cmd) for cmd in commands) and not shutil.which(binary):
            return f"{binary} is missing from the runtime test environment."
    try:
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            with socket.create_connection(listener.getsockname(), timeout=2):
                pass
    except OSError as exc:
        return f"Runtime HTTP checks require loopback bind and connect: {exc}"
    return None


def _save_logs(results: dict, config: Config, issue: str, include_passes: bool) -> None:
    from ..skillcache_trace import sanitize

    root = config.repo_root.resolve()
    directory = root / ".asdlc" / "validation" / issue
    try:
        if directory.resolve() != directory:
            return
    except (OSError, RuntimeError):
        return
    for result in results.values():
        output = result.get("output")
        if (result.get("passed") and not include_passes) or not output:
            continue
        try:
            directory.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=directory, suffix=".log", delete=False,
            ) as log:
                log.write(sanitize(output, limit=8000))
            result["output_path"] = str(Path(log.name).relative_to(root))
        except OSError:
            # The checkpoint still holds the captured output if a file cannot be saved.
            continue


def public_checks(state: PipelineState, config: Config) -> dict:
    issue = state["issue"]
    docs = config.docs_for(issue)
    plan_path = docs / "PLAN.md"
    strategy = load_strategy(docs)
    http = uses_http(strategy)
    if http:
        from ..validation import parse_fields

        plan = parse_fields(plan_path.read_text(encoding="utf-8")) if plan_path.is_file() else {}
        error = http_environment_error(plan.get("Validation", []) + strategy.get("Start", []) + strategy.get("E2E", []))
        if error:
            return {ENVIRONMENT_BLOCKED: {
                "command": "HTTP environment preflight", "stage": "preflight",
                "passed": False, "exit_code": -1, "output": error,
            }}
    results = run_validation(plan_path, config.repo_root)
    for result in results.values():
        result["stage"] = "validation"
    if all_passed(results) and state.get("specs"):
        specs = run_specifications(docs, config.repo_root, state.get("spec_hash"))
        for result in specs.values():
            result["stage"] = "specification"
        results.update(specs)
    if all_passed(results) and strategy.get("E2E"):
        checks = run_with_app(strategy["E2E"], strategy, config.repo_root)
        results.update({f"E2E: {key}": {**result, "stage": "e2e"} for key, result in checks.items()})
    _save_logs(results, config, issue, include_passes=http or bool(strategy.get("E2E")))
    return results


def make_validate_node(config: Config):
    async def _node(state: PipelineState) -> dict[str, Any]:
        results = public_checks(state, config)
        passed = all_passed(results)

        update = base_update(state, "validate", config)
        update["validation"] = results
        if passed or ENVIRONMENT_BLOCKED in results:
            return update

        # Validation failure is the developer's to fix; consume one iteration.
        # A gate with no checks is the planner's fault and is routed to escalate.
        update["iteration"] = state.get("iteration", 0) + 1
        update["failing_agents"] = ["specification" if SPEC_TAMPERED in results or SPEC_INVALID in results else
                                    "planner" if MISCONFIGURED in results else "developer"]
        update["updated_at"] = now_iso()
        return update

    return _node


def make_route_after_validate(config: Config):
    """Conditional edge: list of review nodes (parallel) | 'developer' | 'escalate'."""

    def _route(state: PipelineState):
        validation = state.get("validation", {})
        if all_passed(validation):
            return list(review_agents(state))
        if (NON_RETRYABLE_CHECKS.intersection(validation) or state.get("review_retry_used")
                or state.get("iteration", 0) > config.max_iterations):
            return "escalate"
        return "developer"

    return _route
