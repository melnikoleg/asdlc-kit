"""Held-out acceptance gate — author up-front, grade at the end.

The article's lesson: measure quality with a suite the implementer never sees.
Here a single writer (acceptance-agent) authors ``ACCEPTANCE.md`` during planning,
the developer is told not to read it, and a deterministic subprocess grades it
right before sign-off. Because the suite is never fed back into a developer fix
prompt, it stays an independent objective measure rather than a target to tune
to — a held-out failure escalates to a human instead of looping.

Race-free: one writer for ACCEPTANCE.md, and the grader is plain code, not an
agent writing its own file.
"""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path
from typing import Any

from ..config import Config
from ..specifications import SPEC_TAMPERED, preflight
from ..metrics import build_metric
from ..state import PipelineState
from ..validation import all_passed, load_strategy, misconfigured, parse_fields, run_with_app
from ._common import Runner, base_update, planning_error

ACCEPTANCE_FILE = "ACCEPTANCE.md"
ACCEPTANCE_TAMPERED = "ACCEPTANCE_TAMPERED"


def read_acceptance(docs):
    path = docs / ACCEPTANCE_FILE
    if path.is_symlink() or any(parent.is_symlink() for parent in path.parents):
        raise ValueError("held-out acceptance artifact must not be a symlink")
    content = path.read_bytes()
    content.decode("utf-8")
    return content, sha256(content).hexdigest()


def _acceptance_commands(docs: Path) -> list[str]:
    path = docs / ACCEPTANCE_FILE
    return parse_fields(path.read_text(encoding="utf-8")).get("Acceptance", []) if path.is_file() else []


def _author_prompt(issue: str) -> str:
    return (
        f"Issue: {issue}\n"
        f"Author a HELD-OUT acceptance suite for the criteria in "
        f"docs/{issue}/PRD.md. For each acceptance criterion, write ONE runnable "
        f"shell check as a line `Acceptance: <command>` in "
        f"docs/{issue}/{ACCEPTANCE_FILE} (exit 0 = the criterion holds). "
        f"This suite is graded automatically and the developer must NOT see it: "
        f"do not place these commands in PLAN.md, IMPLEMENTATION.md, or any code. "
        f"Derive checks from the acceptance criteria independently of public Validation/E2E commands. "
        f"Exercise real behavior at the public entry point. Before calling an existing API, "
        f"inspect its definition and callers and use the accepted argument types. "
        f"For example, pass a pathlib.Path to a Python API that expects a Path. "
        f"For a required regression test, "
        f"verify detection of the original defect when a baseline is available. Avoid checking "
        f"source text, exact command spelling, or test implementation details. "
        f"Assert status without parsing the body when the HTTP contract specifies only a status. "
        f"Read the test strategy in PLAN.md (TEST_STRATEGY.md for older plans). If it declares Start/Healthcheck, "
        f"the app is already running at that address while your checks execute. Read ASDLC_TEST_PORT, "
        f"ASDLC_TEST_DATA_DIR and ASDLC_TEST_RUN_ID from the environment as needed. Then "
        f"write real end-to-end checks (curl/HTTP for http-api, a Playwright script "
        f"for web-ui, direct invocation for cli) - never include the Start command. "
        f"End with your JSON verdict."
    )


def make_acceptance_author_node(config: Config, runner: Runner):
    """Generative node: write the held-out suite before implementation."""

    async def _node(state: PipelineState) -> dict[str, Any]:
        issue = state["issue"]
        result = await runner("acceptance", _author_prompt(issue), config)
        metric = build_metric("acceptance", result.status, result.usage, state.get("iteration", 0))
        error = planning_error("acceptance", result)
        if not error and not _acceptance_commands(config.docs_for(issue)):
            error = f"no `Acceptance:` lines in {ACCEPTANCE_FILE}"
        # Still the planning phase; does NOT set a verdict (would pollute the
        # review fan-out routing for the qa/reviewer nodes).
        update = base_update({**state, "planning_error": error}, "acceptance", config, metric=metric)
        update["planning_error"] = error
        update["artifacts"] = result.artifacts
        return update

    return _node


def make_acceptance_gate_node(config: Config):
    """Deterministic node: run the held-out suite once review has approved."""

    async def _node(state: PipelineState) -> dict[str, Any]:
        docs = config.docs_for(state["issue"])
        if state.get("specs"):
            digest, error = preflight(docs)
            if error or digest != state.get("spec_hash"):
                update = base_update(state, "review", config)
                update["acceptance"] = {
                    SPEC_TAMPERED: {
                        "command": SPEC_TAMPERED, "exit_code": -1,
                        "output": error or "approved spec contract modified during review/QA",
                        "passed": False,
                    }
                }
                return update
        try:
            content, digest = read_acceptance(docs)
            if not state.get("acceptance_hash") or digest != state["acceptance_hash"]:
                raise ValueError("held-out acceptance artifact changed since approval")
        except (OSError, ValueError) as exc:
            update = base_update(state, "review", config)
            update["acceptance"] = {ACCEPTANCE_TAMPERED: {
                "command": ACCEPTANCE_TAMPERED, "exit_code": -1,
                "output": str(exc), "passed": False,
            }}
            return update
        commands = parse_fields(content.decode("utf-8")).get("Acceptance", [])
        strategy = load_strategy(docs)
        # Held-out checks use the same test app as public validation.
        results = (
            run_with_app(commands, strategy, config.repo_root)
            if commands
            else misconfigured(f"no `Acceptance:` lines in {ACCEPTANCE_FILE}")
        )
        update = base_update(state, "review", config)
        update["acceptance"] = results
        return update

    return _node


def make_route_after_acceptance(config: Config):
    """Conditional edge: 'readiness' if the held-out suite passes, else 'escalate'."""

    def _route(state: PipelineState) -> str:
        return "readiness" if all_passed(state.get("acceptance", {})) else "escalate"

    return _route
