# asdlc-runtime — LangGraph orchestrator for the Agentic SDLC Kit

A deterministic, server-grade orchestration layer for the SDLC pipeline. It runs
the **same** Claude Code agents defined in `.claude/agents/*.md` (through headless
`claude -p`), but wires them into a LangGraph state machine so the *topology* is
guaranteed by code rather than by the model's good will.

## Parallel feature work

Use a dedicated Git worktree for each feature. Use your coding agent's worktree
support or create one with Git. Run ASDLC from that checkout to reuse it. HTTP
callers can pass an existing linked checkout as `worktree` in the start request. Standalone CLI and
HTTP starts create a new branch and checkout under `~/.codex/worktrees`
(`ASDLC_WORKTREE_ROOT` can override the directory). Use the same issue name for
status, approval, and resume. The checkpoint remains in the primary checkout
by default and records the issue's checkout and provider.

Use `ASDLC_TEST_PORT` when binding a test app and in health checks and clients.
Use `ASDLC_TEST_DATA_DIR` for files or `ASDLC_TEST_RUN_ID` to name writable
services such as a database or Compose project. The runner passes these values
to Start, Healthcheck, test and Stop commands, and shuts down the app after the
checks. Use `StartTimeout:` in seconds if the test app needs more startup time.
Use `E2ETimeout:` in PLAN.md to set the per-command timeout for app-backed and
E2E checks. Set a positive integer in seconds. The default is 600 seconds.
Existing fixed-port plans keep their behavior and must be run serially.

On completion or the next status check after merge, the runtime can remove a
clean, merged worktree it created. It checks Git ancestry against the default
branch. If you squash or rebase a merge, Git may not report the feature tip as
an ancestor. Codex retains ownership of its own worktrees.

## Why this exists

An LLM-driven orchestration (the model following a prose pipeline) is
best-effort: the model can skip the approval gate, not actually run validation,
declare `APPROVED` without checking, or mis-count the fix-loop.

This package moves the deterministic parts **out of the LLM and into graph code**:

| Concern | Native (LLM-driven) | Here (code-enforced) |
|---|---|---|
| Approval gate | Text "MANDATORY STOP" | `interrupt()` — physically blocks |
| Fix-loop limit | Counter the model updates | Real counter in a conditional edge |
| Validation | Agent *asked* to run commands | Graph runs them via `subprocess`, records real output |
| State | Derived from artifact presence | Typed state written by node code, mirrored to `STATE.json` for the dashboard |
| Resume after crash | `--resume` re-reads JSON | Durable checkpointer (SQLite/Postgres) |

The LLM still does all generative work; agent definitions and rules in `.claude/`
remain the single source of truth. The runner selects Claude Code or Codex CLI
per pipeline and optionally per role. Claude Code hooks do not run in Codex.

## Topology

```
START → codebase → product → planner → architect → specification → spec_preflight
      → acceptance → approval ⏸(interrupt)
      → developer → validate ──fail──▶ developer (fix) | escalate
                          └─pass─▶ [reviewer ‖ qa (‖ devops if --devops)] → aggregate

validate = PLAN.md `Validation:` commands, approved executable `Spec:` checks
(unless --no-specs), then the plan's `E2E:` against the booted app.
codebase is skipped (no LLM call) on a greenfield repo.
A planning agent that is not APPROVED, or an ACCEPTANCE.md without checks,
escalates before approval.
aggregate ──all APPROVED──▶ acceptance_gate ──pass──▶ readiness → END
                                            └─fail─▶ escalate → END
          ──NEEDS_FIX & budget left──▶ developer (fix)
          ──budget exhausted──▶ escalate → END

acceptance authors a held-out suite the developer never reads; acceptance_gate
grades it deterministically as an objective final check, against the booted app
when the plan declares Start/Healthcheck. Older issues can still use TEST_STRATEGY.md.
```

## Install

```bash
# from the repo root
pip install -e .            # core (SQLite checkpointer)
pip install -e '.[postgres]'  # production Postgres checkpointer
pip install -e '.[server]'    # FastAPI server
pip install -e '.[dev]'       # tests
```

## Configuration (env)

| Var | Default | Purpose |
|---|---|---|
| `CHECKPOINT_BACKEND` | `sqlite` | `sqlite` (dev) or `postgres` (prod). |
| `DB_URL` | — | Required when backend is `postgres`. |
| `ASDLC_SQLITE_PATH` | `.asdlc/checkpoints.sqlite` | SQLite checkpoint file. |
| `ASDLC_MAX_ITERATIONS` | `3` | Fix-loop budget before escalation. |
| `ASDLC_REPO_ROOT` | auto-detected | Repo containing `.claude/`. |
| `ASDLC_MODEL_SMART` | — | Override the model for the **smart** tier (product, planner, architect, reviewer). |
| `ASDLC_MODEL_WORKER` | — | Override the model for the **worker** tier (developer, qa, devops, acceptance). |
| `ASDLC_MODEL_<NODE>` | — | Override one agent (e.g. `ASDLC_MODEL_DEVELOPER`). Beats the tier override. |

Model resolution (most specific wins): `ASDLC_MODEL_<NODE>` → tier
(`ASDLC_MODEL_SMART`/`ASDLC_MODEL_WORKER`) → each agent's frontmatter `model:`.
Swap a whole mix for one run, then compare cost in `docs/{issue}/METRICS.json` /
the `## Model Economics` section of `PRODUCTION_READINESS.md`.

## Provider defaults

The default provider is Codex. Configure
hybrid runs using `--provider claude|codex` and repeatable
`--agent-provider ROLE=PROVIDER`. Saved routing is restored on approve/resume.
Use `ASDLC_CODE_MODE=1` to opt into experimental Code Mode.
For full details, see [provider routing](../docs/providers.md) and
[Code Mode setup](../docs/setup/codex-code-mode.md).

## Usage — CLI

Provider selection: `asdlc-runtime demo-feature "Build TODO API" --provider codex`.
For hybrid routing add `--agent-provider developer=codex` (repeatable).
Selections are checkpointed and reused on `--approve`/`--resume`. See
[Provider setup](../docs/providers.md).


```bash
# Start (runs up to the approval gate, then pauses)
asdlc-runtime demo-feature "Build a TODO REST API"

# Approve / cancel the paused pipeline
asdlc-runtime demo-feature --approve
asdlc-runtime demo-feature --cancel

# Show saved stage and recommended next action
asdlc-runtime demo-feature --status

# Resume from the last checkpoint after a crash
asdlc-runtime demo-feature --resume

# Retry a specification-only preflight escalation after fixing runtime code
asdlc-runtime demo-feature --retry-spec-preflight

# Rerun a specification author that returned NEEDS_FIX before approval
asdlc-runtime demo-feature --retry-spec-author
```

Retry uses the saved checkout and providers. It reruns structural preflight,
authors held-out acceptance, and pauses for human approval. Issues that reached
approval or implementation cannot be retried this way. Existing specification
files are never rewritten. New failed preflights record a contract fingerprint;
older checkpoints without one can only verify file stability from retry onward.
Those checkpoints were never approved. Current specifications become a fresh
contract on retry and must pass held-out authoring and the normal new approval
gate before implementation.

Author retry reruns the specification agent, then structural preflight and
held-out authoring before pausing for approval. It rejects checkpoints that
have reached approval or implementation. Resume normally after a crash.
Approval also records the SHA-256 of `ACCEPTANCE.md`. The held-out gate
checks the same bytes before running commands and escalates if they changed.
Previously approved checkpoints without an acceptance hash fail closed at the
held-out gate and need a new approved run.

If public specifications change while a run is paused for approval, run
`asdlc-runtime <issue> --refresh-spec-preflight`. This validates the edited
contract, reruns independent acceptance authoring and pauses for fresh approval.
It rejects unchanged contracts and runs that have reached implementation.

For an approved run with a recognized validation infrastructure failure, fix the
environment and run `asdlc-runtime <issue> --retry-validation`. This checks the
frozen contract, reruns validation and requires fresh reviews before acceptance.

For an exhausted review, QA or developer validation failure, correct the
underlying issue and run
`asdlc-runtime <issue> --retry-review`. This grants one developer pass followed
by validation, fresh reviews and held-out acceptance. The saved checkout and
providers are retained. The approved contract must remain unchanged. Developer
validation failures require a prior completed review and QA pass in the
checkpoint history. Infrastructure and misconfiguration failures are ineligible.

HTTP equivalents are POST /pipelines/{issue}/retry-spec-author and
POST /pipelines/{issue}/retry-spec-preflight.

The thread id is the issue name, so approve/resume work across separate processes.

## Usage — HTTP server

```bash
uvicorn runtime.server:app
# POST /pipelines                {"issue","requirement"}     → start (pauses at gate)
# POST /pipelines/{issue}/approve {"decision":"approve"}     → resume
# GET  /pipelines/{issue}                                     → state snapshot
# GET  /metrics                                               → usage metrics (JSON)
# GET  /dashboard                                             → usage dashboard (HTML)
```

## Usage dashboard — which skills ran, tokens, cost & timing

Every agent run records a real metric — the agent (skill) invoked, its model,
verdict, token counts, cost and duration, all captured from
`claude -p --output-format json` (no estimates). Records accumulate in pipeline state and are
mirrored to `docs/{issue}/METRICS.json` as the graph runs.

Render a self-contained, theme-aware HTML dashboard aggregating every pipeline:

```bash
python -m runtime.dashboard              # writes ./dashboard.html
python -m runtime.dashboard --print      # HTML to stdout
asdlc-dashboard -o report.html           # installed console script
```

Or serve it live from the running server at `GET /dashboard` (and the raw
aggregate at `GET /metrics`). The dashboard shows total token/cost/time KPIs, a
per-agent token-spend breakdown, per-pipeline totals, and a recent-runs log.

Use the [paired benchmark](../docs/benchmark.md) to compare SkillCache off, cold and warm runs.

## Optional grounded codebase capsules

Use `--skill-cache` on initial runs to capture a qualified capsule from a
successful `codebase-agent` invocation. If a later issue has the **exact same
requirement** and an identical source/workspace snapshot (including agent
instructions), the capsule replays the observed `CODEBASE_CONTEXT.md` and
avoids that agent call. Failure, drift, and cache corruption all fall back to
the normal generative node. The pipeline still runs the same approval and
acceptance gates. See [skill cache](../docs/skill-cache.md).

## Tests

```bash
python -m pytest runtime/tests -o asyncio_mode=auto
```

`test_graph_flow.py` runs the whole graph with a **mock runner** (no LLM calls)
and asserts the determinism guarantees: the interrupt blocks before `developer`,
the fix-loop is hard-capped, the reviewer re-checks every fix, and terminal
states (`done` / `escalated`) are reached deterministically.

## dev → prod checkpointer

Development uses SQLite (zero setup). For production set
`CHECKPOINT_BACKEND=postgres` and `DB_URL=postgresql://…` — **no code change**,
the graph wiring is identical. Postgres gives durable, concurrent-safe state for
multiple pipelines and horizontal scaling.

## Generic SkillCache executor

Run with `--skill-cache` to enable provider-neutral trace capture, isolated
capsule compilation, three-gate qualification, and model-guided warm reuse.
A separate `asdlc-skillcache` command provides `compile`, `lookup`, `inspect`,
`qualify`, `start`, and `continue` operations. See
[the SkillCache design and security notes](../docs/skill-cache.md).
