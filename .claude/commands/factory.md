---
name: factory
description: Start or manage an ASDLC pipeline on explicit request in Claude Code.
argument-hint: <what to build> or <issue> --status|--approve|--cancel|--resume|--retry
---

Run from the project root. Prefer `.asdlc-venv/bin/asdlc-runtime`, then `asdlc-runtime` on PATH. Use the same checkout and issue for follow-ups.

- Start with `asdlc-runtime <issue> "<requirement>" --provider claude`. Derive a kebab-case issue name if needed. Honor explicit provider and optional flags supplied by the user. Specs are on by default; pass `--no-specs` only when the user asks.
- Before starting, run `git status --short`. If it lists files the feature needs, or `.claude/` itself is uncommitted, tell the user and ask before starting: a new issue worktree contains only committed files.
- At the approval gate, relay the runtime's summary in the user's language: one or two sentences on what will be built, then one line per criterion with its result. Put `⚠` specs first and read each one, then say whether it is a regression check or an empty test. Link the PRD and plan. Ask one yes/no question. A clear yes to it is the confirmation: run `--approve` yourself. Do not send `--approve` without it.
- Run `--status`, `--approve`, `--cancel`, `--resume` or `--retry` against the saved issue without provider flags. Use `--retry` after the cause of a stopped run is fixed. Check status before continuing an interrupted run and resume once the original process has stopped.
- Let the runtime perform every pipeline stage. At the end, report the check counts, branch, worktree and the commit and merge commands it prints, or the reason it stopped. Do not commit or merge unless the user asks.
