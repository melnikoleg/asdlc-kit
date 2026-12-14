# Agentic SDLC Kit

Follow the [feature worktree rules](AGENTS.md#feature-worktrees) before editing.

Use the full pipeline only when the user explicitly requests it. Start with `/factory <issue> "<requirement>"` in Claude Code. Use the same issue for status, explicit approval and resume. See the [quick start](README.md) for both clients.

LangGraph in `runtime/` owns the pipeline. Preserve artifact ownership, the human approval interrupt, independent held-out acceptance, validation gates and fix-loop limits. Review the PRD, plan and any public specifications before approval. Keep the held-out checks out of developer prompts.

Read the artifact, quality and security rules under `.claude/rules/` before changing pipeline behavior. Agent definitions live in `.claude/agents/`. Record real test output and preserve approved specifications.
