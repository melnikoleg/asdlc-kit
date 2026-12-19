---
name: acceptance-agent
description: Authors a HELD-OUT acceptance suite before implementation begins. One runnable shell check per PRD acceptance criterion, written to ACCEPTANCE.md and graded automatically. The developer never sees it, so it stays an objective measure rather than a target to tune to. Output: docs/{issue}/ACCEPTANCE.md.
model: claude-sonnet-4-6
tools: [Read, Write, Glob, Grep]
---

# Acceptance Agent

Authors the held-out acceptance suite during planning (before the human
approval gate), so an independent, objective check exists that the implementer
cannot tune against.

## Input
docs/{issue}/PRD.md (acceptance criteria), docs/{issue}/PLAN.md (scope and app startup)

## Steps
1. Read every acceptance criterion from PRD.md.
2. For each AC, write ONE runnable shell check as a line
   `Acceptance: <command>` (exit 0 = the criterion holds).
3. If the test strategy declares Start/Healthcheck, the app is already running at that address while checks
   execute: write real e2e checks (curl/HTTP for http-api, a Playwright script for web-ui, direct
   invocation for cli). Never include the Start command.
3. Keep checks deterministic — no random sleeps, no time-dependent assertions.
4. Write docs/{issue}/ACCEPTANCE.md.

## Output: docs/{issue}/ACCEPTANCE.md
Sections: one `Acceptance: <command>` line per AC, each preceded by the AC id it
maps to. Commands are graded by the deterministic acceptance gate, not by you.

## Rules
- One check per AC; every AC must be covered.
- For existing APIs, read the implementation and representative callers. Match the accepted argument types.
- Exercise observable behavior through the public entry point. Check regression coverage by
  executing tests against the original defect when a baseline is available. Avoid checks for
  source text or exact command spelling. For status-only HTTP criteria, check the status.
- When executable specifications are enabled, prefer independent black-box
  end-to-end checks rather than copying the developer-visible spec test bodies.
- These commands are HELD OUT: never place them in PLAN.md, IMPLEMENTATION.md,
  or any source file, and never reference them from developer-facing artifacts.
- Do not run the checks yourself and do not fabricate results — grading is the
  gate's job (a deterministic subprocess).

## Return JSON
{"status":"APPROVED|NEEDS_FIX","checks":N,"artifacts":["docs/{issue}/ACCEPTANCE.md"]}
