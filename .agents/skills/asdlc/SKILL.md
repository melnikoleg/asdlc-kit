---
name: asdlc
description: Start or manage an ASDLC pipeline when the user explicitly asks for it in Codex chat.
---

Run from the target project's root. Prefer `.asdlc-venv/bin/asdlc-runtime`; use `asdlc-runtime` on PATH if the local copy is absent. If neither exists, use the kit's project installation instructions. Run from the Codex task worktree when there is one. The runtime keeps the issue’s checkout and provider for follow-ups.

- Start with `asdlc-runtime <issue> "<requirement>" --provider codex`. Derive a kebab-case issue name if the user did not supply one. Pass optional flags the user requests. If the bundled Codex CLI path is available in `CODEX_APP_RUNTIME_CLI_PATH` but `codex` is missing from PATH, add that executable's directory to PATH for the run.
- At the approval gate, summarize the PRD, PLAN and any ADR or public specifications. List every spec that `spec_baseline` marks `green`: it passes before implementation, so it is either a regression check or an empty test. Link the plan and ask the user to confirm it. Do not send `--approve` without their explicit confirmation for this issue.
- For follow-ups, run `asdlc-runtime <issue> --status`, `--approve`, `--cancel` or `--resume`. Do not pass provider flags. Check status before continuing an interrupted run and resume once the original process has stopped.
- If the chat sandbox blocks launching a nested Codex CLI, ask for normal tool approval to run only the project runtime command. Check status and resume the saved issue if it already exists. The runtime keeps every child agent in its configured sandbox.
- Let the runtime perform every pipeline stage. Report the result and verification evidence it returns.
