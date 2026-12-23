---
name: asdlc
description: Start or manage an ASDLC pipeline when the user explicitly asks for it in Codex chat.
---

Run from the target project's root. Prefer `.asdlc-venv/bin/asdlc-runtime`; use `asdlc-runtime` on PATH if the local copy is absent. If neither exists, use the kit's project installation instructions. Run from the Codex task worktree when there is one. The runtime keeps the issue’s checkout and provider for follow-ups.

- Start with `asdlc-runtime <issue> "<requirement>" --provider codex`. Derive a kebab-case issue name if the user did not supply one. Pass optional flags the user requests. Specs are on by default; pass `--no-specs` only when the user asks. If the bundled Codex CLI path is available in `CODEX_APP_RUNTIME_CLI_PATH` but `codex` is missing from PATH, add that executable's directory to PATH for the run.
- Before starting, run `git status --short`. If it lists files the feature needs, or `.claude/` itself is uncommitted, tell the user and ask before starting: a new issue worktree contains only committed files.
- At the approval gate, relay the runtime's summary in the user's language: one or two sentences on what will be built, then one line per criterion with its result. Put `⚠` specs first and read each one, then say whether it is a regression check or an empty test. Link the PRD and plan. Ask one yes/no question. A clear yes to it is the confirmation: run `--approve` yourself. Do not send `--approve` without it.
- For follow-ups, run `asdlc-runtime <issue> --status`, `--approve`, `--cancel`, `--resume` or `--retry`. Do not pass provider flags. Use `--retry` after the cause of a stopped run is fixed. Check status before continuing an interrupted run and resume once the original process has stopped.
- If the chat sandbox blocks launching a nested Codex CLI, ask for normal tool approval to run only the project runtime command. Check status and resume the saved issue if it already exists. The runtime keeps every child agent in its configured sandbox.
- Let the runtime perform every pipeline stage. At the end, report the check counts, branch, worktree and the commit and merge commands it prints, or the reason it stopped. Do not commit or merge unless the user asks.
