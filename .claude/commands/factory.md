---
name: factory
description: Start or manage an ASDLC pipeline on explicit request in Claude Code.
argument-hint: <issue> "<requirement>" or <issue> --status|--approve|--cancel|--resume
---

Run from the project root. Prefer `.asdlc-venv/bin/asdlc-runtime`, then `asdlc-runtime` on PATH. Use the same checkout and issue for follow-ups.

- Start with `asdlc-runtime <issue> "<requirement>" --provider claude`. Derive a kebab-case issue name if needed. Honor explicit provider and optional flags supplied by the user.
- At the approval gate, summarize the PRD, PLAN and any ADR or public specifications. List every spec that `spec_baseline` marks `green`: it passes before implementation, so it is either a regression check or an empty test. Link the plan and ask the user to confirm it. Do not send `--approve` without their explicit confirmation for this issue.
- Run `--status`, `--approve`, `--cancel` or `--resume` against the saved issue without provider flags. Check status before continuing an interrupted run and resume once the original process has stopped.
- Let the runtime perform every pipeline stage. Report the result and verification evidence it returns.
