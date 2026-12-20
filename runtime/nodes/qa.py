"""QA node — tests mapped to ACs → QA.md (qa-agent)."""

from __future__ import annotations

from ..config import Config
from ..state import PipelineState
from ..validation import all_passed, load_strategy
from ._common import Runner, make_review_node
from .validate import public_checks, uses_http


def _prompt(state: PipelineState, config: Config) -> str:
    issue = state["issue"]
    strategy = load_strategy(config.docs_for(issue))
    if uses_http(strategy) or strategy.get("E2E"):
        evidence = "\n".join(
            f"- {result.get('stage', 'validation')}: {result['command']} "
            f"(exit {result['exit_code']}); output: {result.get('output_path') or '(empty)'}"
            for result in state.get("validation", {}).values()
        )
        return (
            f"Issue: {issue}\n"
            f"Review test coverage against docs/{issue}/PRD.md and PLAN.md. "
            "Use the runtime's command evidence below in QA.md. "
            "The host runtime executes the declared checks and retests after QA. "
            "Inspect and add tests for coverage gaps. Run sandbox-compatible tests and mark "
            "host-dependent checks pending host validation. Approve QA if coverage is adequate "
            "and only host checks remain. "
            "For status-only criteria, assert the HTTP status without decoding the response body. "
            "Judge coverage and report genuine blockers in QA.md; return your JSON verdict.\n"
            f"Runtime evidence:\n{evidence}"
        )
    return (
        f"Issue: {issue}\n"
        f"Write tests for every acceptance criterion in "
        f"docs/{issue}/PRD.md. Use the test strategy in PLAN.md (TEST_STRATEGY.md for older plans) and cover each "
        f"declared layer (Playwright for ui-e2e, an HTTP client for api-e2e, subprocess "
        f"for cli, unit otherwise). Run sandbox-compatible tests. Cite the runtime's "
        f"validation evidence for checks requiring loopback, Docker, or other unavailable host capabilities. "
        f"Capture real test output. Write docs/{issue}/QA.md "
        f"with an AC coverage map and a Verdict line. End with your JSON verdict."
    )


def make_qa_node(config: Config, runner: Runner):
    review = make_review_node("qa", _prompt, config, runner)

    async def _node(state: PipelineState) -> dict:
        update = await review(state)
        strategy = load_strategy(config.docs_for(state["issue"]))
        if update["verdicts"]["qa"] == "APPROVED" and (uses_http(strategy) or strategy.get("E2E")):
            checks = public_checks(state, config)
            if not all_passed(checks):
                update["verdicts"]["qa"] = "NEEDS_FIX"
            update["validation"] = checks
        return update

    return _node
