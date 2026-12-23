"""Planner node — PRD.md → PLAN.md (planner-agent)."""

from __future__ import annotations

from pathlib import Path

from ..config import Config
from ..state import PipelineState
from ..validation import parse_fields
from ._common import Runner, make_generative_node


def _prompt(state: PipelineState, config: Config) -> str:
    issue = state["issue"]
    return (
        f"Issue: {issue}\n"
        f"Read docs/{issue}/PRD.md and decompose it into docs/{issue}/PLAN.md. "
        f"Every phase MUST include a one-line `Validation: <shell command>`; the runtime "
        f"executes that line and ignores headings and code blocks. "
        f"Add a Test Strategy section to PLAN.md (use the Codebase Context "
        f"section of PRD.md if present) with unbulleted `Key: value` lines: Stack, Type (web-ui|http-api|cli|library), "
        f"Layers (subset of unit, integration, api-e2e, ui-e2e), Tooling, and for "
        f"web-ui/http-api a foreground `Start:` command bound to `$ASDLC_TEST_PORT`, a "
        f"`Healthcheck:` URL using that port, and an `E2E:` command. Record non-trivial design choices in a Decisions section; its "
        f"constraints bind the developer. Use only necessary phases and "
        f"include test setup only when needed. List public checks only; leave the "
        f"choice of held-out checks to the independent acceptance author. "
        f"End with your JSON verdict."
    )


def _check(docs: Path) -> str | None:
    plan = docs / "PLAN.md"
    if plan.is_file() and parse_fields(plan.read_text(encoding="utf-8")).get("Validation"):
        return None
    return "no `Validation:` command lines in PLAN.md"


def make_planner_node(config: Config, runner: Runner):
    return make_generative_node("planner", "plan", _prompt, config, runner, _check)
